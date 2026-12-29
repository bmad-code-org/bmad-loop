"""Core data model: story lifecycle phases, per-task records, run state."""

# Strict-checked under #245 Stage 2, with the two rules below relaxed for this
# file only. `reportUnknownVariableType`: the dataclass collection fields use the
# idiomatic `field(default_factory=list|dict)`, which pyright can only infer as
# `list[Unknown]` / `dict[Unknown, Unknown]` (it does not fold the declared
# annotation back into the factory) though the fields are correctly typed.
# `reportUnknownArgumentType`: `from_dict` / snapshot readers pull values out of
# run-persisted `dict[str, Any]`, so isinstance-narrowing an `Any` value yields
# Unknown at that boundary. Both are inherent to the persistence edge, not
# annotation drift; every other strict rule stays on.
# pyright: reportUnknownArgumentType=false, reportUnknownVariableType=false

from __future__ import annotations

import base64
import math
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from .mountpaths import project_offset, rebased_project


class Phase(StrEnum):
    PENDING = "pending"
    DEV_RUNNING = "dev-running"
    DEV_VERIFY = "dev-verify"
    REVIEW_RUNNING = "review-running"
    REVIEW_VERIFY = "review-verify"
    COMMITTING = "committing"
    # an isolated unit committed in its worktree, awaiting integration onto the
    # target; not terminal: the integration lane drives it on to its landing phase
    # (`StoryTask.landing_phase`) once its merge-back lands
    BUILT = "built"
    # sweep-only: the triage session classifying open deferred-work entries
    TRIAGE_RUNNING = "triage-running"
    TRIAGE_VERIFY = "triage-verify"
    DONE = "done"
    DEFERRED = "deferred"
    ESCALATED = "escalated"
    # the story's agent-doable work is finished and COMMITTED, but its acceptance
    # criteria include external actions only a human can perform (buy a domain,
    # publish a DNS record). Terminal like DONE — the run moves on rather than
    # halting — but not DONE: the outstanding actions are recorded on the task.
    # Deliberately NOT a pause: an operator-owed story must never block the
    # stories behind it (contrast the spec's `Block If:` -> blocked -> CRITICAL
    # -> pause channel, which is run-halting by design).
    AWAITING_OPERATOR = "awaiting-operator"


# Terminal = the orchestrator will not drive this story further in this run. It
# says nothing about success: DONE and AWAITING_OPERATOR carry a commit, DEFERRED
# and ESCALATED do not.
TERMINAL_PHASES = frozenset({Phase.DONE, Phase.DEFERRED, Phase.ESCALATED, Phase.AWAITING_OPERATOR})

# Operator-facing labels for phases whose value would mislead on screen. `built`
# is also a v7 plan status (the build skill's verified-implementation mark) shown
# beside the task phase in tickets mode, so the run phase reads `awaiting-merge`.
# Display only: state.json and the `--json` documents keep the Phase value.
_PHASE_LABELS: dict[Phase, str] = {Phase.BUILT: "awaiting-merge"}


def phase_label(phase: Phase) -> str:
    """The text `status` and TUI label for ``phase``: its value, except where
    `_PHASE_LABELS` gives an unambiguous operator-facing word."""
    return _PHASE_LABELS.get(phase, phase.value)


# Pause stages recorded in RunState.paused_stage
PAUSE_SPEC_APPROVAL = "spec-approval"
PAUSE_EPIC_BOUNDARY = "epic-boundary"
PAUSE_ESCALATION = "escalation"
# Raised by Engine._refuse_gated_story: the picked story is named by the `gate:`
# line of a deferred-work entry that has not landed. Produced before the story is
# recorded in state.tasks, so a resume re-picks it and re-reads the ledger.
PAUSE_STORY_GATE = "story-gate"
# stories-mode HITL checkpoints (independent per story). PLAN fires after a
# spec_checkpoint story's plan-halt leg (ready-for-dev, awaiting human plan
# review before implementation); STORY fires after a done_checkpoint story's
# commit (skip-if-last). Both re-arm through the same resume path.
PAUSE_PLAN_CHECKPOINT = "plan-checkpoint"
PAUSE_STORY_CHECKPOINT = "story-checkpoint"
# An `[environment] probe` failed right before a session dispatch (DW-523): the
# environment, not the story, blocks the run, so nothing was charged or rolled
# back and resume re-probes before dispatching. Reserved for the dispatch gate.
PAUSE_ENVIRONMENT = "environment"
# tickets-mode pick-time pauses (BMAD v7 ticket tree). HITL: the next ticket in
# build order is a human-in-the-loop ticket; REFINE: it needs refining (a bug, an
# unrefined backlog leaf, or an open `unknown`) before a build can start; TREE: the
# tree itself blocks the run — the pinned initiative changed, `tickets.py` faulted,
# or only tickets this run did not start stand in the way. All three are raised
# before the ticket is recorded in state.tasks, so a resume re-picks and re-reads
# the tree. A refined `plan_checkpoint`, an epic awaiting closure and a blocked
# plan reuse PLAN_CHECKPOINT, EPIC_BOUNDARY and ESCALATION.
PAUSE_TICKET_HITL = "ticket-hitl"
PAUSE_TICKET_REFINE = "ticket-refine"
PAUSE_TICKET_TREE = "ticket-tree"
# Parallel fan-out only: a coordinator pause caused by one of its worker runs (a
# worker that paused, died without an outcome, or whose outcome or unit could not
# be adopted); its reason names that worker run and its remedy.
PAUSE_WORKER_DRAIN = "worker-drain"

# Where an environment fault was detected (DW-523), as recorded in
# `StoryTask.env_fault_site`. A CLOSED vocabulary: `verify:<role>` — a verify
# pass reported the env fault itself (a failed preflight probe, a declared
# `[verify] env_fault_rc`, rc 126/127); `probe:decision:<role>` — a failure the
# deciders would have charged (retry / defer) was re-probed and a probe failed;
# `probe:claim:<role>` — a session claimed an environment fault and a probe
# confirmed it; `probe:dispatch:<role>` — a probe failed before a session launch.
ENV_FAULT_SITE_DISPATCH_PREFIX = "probe:dispatch:"
ENV_FAULT_SITES = frozenset(
    {
        "verify:dev",
        "verify:fix",
        "verify:review",
        "probe:decision:dev",
        "probe:decision:fix",
        "probe:decision:review",
        "probe:decision:workflow",
        "probe:claim:dev",
        "probe:claim:fix",
        "probe:claim:review",
        "probe:claim:workflow",
        f"{ENV_FAULT_SITE_DISPATCH_PREFIX}dev",
        f"{ENV_FAULT_SITE_DISPATCH_PREFIX}review",
    }
)

# The bound on a session's "Environment fault:" claim (DW-523): synthesized under
# it by `devcontract` and re-applied by `escalation.env_fault_claim`, because a
# third-party adapter's result document is not bound by the first-party writer.
ENV_FAULT_CLAIM_LIMIT = 500

# Reasons recorded in RunState.sweeps_refused (trigger -> reason). A CLOSED
# vocabulary of short slugs, deliberately not a formatted exception: `bmad-loop
# diagnose` renders run state through `sanitize.guard`, which *raises*
# LeakDetected on a home-path hit rather than redacting it (genuine PII never
# auto-repairs — sanitize.py). A free-form `str(e)` here would therefore make the
# dump fail outright on exactly the runs worth dumping, and the per-value
# `looks_like_identifier` filter would blank it anyway. Add a slug, never a
# message.
SWEEP_REFUSED_NOT_STARTED = "not-started"  # the launch raised before a child existed
SWEEP_REFUSED_FAILED = "failed"  # a child started, then failed
SWEEP_REFUSED_DIRTY = "dirty"  # the worktree was unclean, or `git status` faulted

# The `TokenUsage.by_model` key for usage a parser read but cannot pin on a
# model (no model on the line, a codex token_count before any turn_context, a
# multi-model opencode V2 parent). Angle-bracketed so it can never collide with
# a real model id; present only when its total is nonzero.
UNATTRIBUTED_MODEL = "<unattributed>"


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # Sources the parser skipped as unreadable, so the totals above are a lower
    # bound. Each entry is "<file name>: <ExcType>": no directory and no message,
    # because a home path or quoted transcript text must not reach the journal.
    # Diagnostic only, and left out of equality, `add` and `to_dict`. The engine
    # journals it on `session-end` as `usage_unread`. APPENDED.
    unread: tuple[str, ...] = field(default=(), compare=False)
    # The distinct model ids the session ran, as its parser observed them:
    # None = this parser has no model source (and every hand-built TokenUsage);
    # () = the parser tracks models and found none; otherwise first-seen order,
    # main session first, so element 0 is the launched session's model. Parsers
    # set it through the constructor (`add` drops it). Diagnostic only, and left
    # out of equality, `add` and `to_dict` like `unread`. The engine journals it
    # on `session-end` as `models` / `models_unresolved`. APPENDED.
    models: tuple[str, ...] | None = field(default=None, compare=False)
    # The same usage split per observed model (DW-618): each value's four
    # counts, summed field-wise over the map, equal the totals above. Keys are
    # elements of `models` (in `models` order) plus `UNATTRIBUTED_MODEL` for
    # usage the parser could not attribute. None exactly when `models` is None;
    # a value's own `models`/`by_model` stay None. Built by `settle_by_model`.
    # Diagnostic only, and left out of equality, `add` and `to_dict` like
    # `models`. The engine journals it on `session-end` as `tokens_by_model`.
    # APPENDED.
    by_model: dict[str, "TokenUsage"] | None = field(default=None, compare=False)

    def add(self, other: "TokenUsage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_creation_tokens += other.cache_creation_tokens

    @property
    def total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_creation_tokens
        )

    def weighted_total(self, cache_read_weight: float) -> int:
        """Cost-proportional total: cache reads are billed at ~0.1x base input
        on all supported vendors (Anthropic/OpenAI/Gemini, June 2026), so raw
        totals mostly measure context re-reads; the budget discounts them."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + round(self.cache_read_tokens * cache_read_weight)
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TokenUsage":
        return cls(
            input_tokens=int(d.get("input_tokens", 0)),
            output_tokens=int(d.get("output_tokens", 0)),
            cache_read_tokens=int(d.get("cache_read_tokens", 0)),
            cache_creation_tokens=int(d.get("cache_creation_tokens", 0)),
        )


def settle_by_model(
    buckets: Mapping[str | None, TokenUsage], models: tuple[str, ...]
) -> dict[str, TokenUsage]:
    """A parser's per-model buckets as a `TokenUsage.by_model` map: the keys
    that are in `models`, in `models` order, then `UNATTRIBUTED_MODEL` holding
    every other bucket (None = no model known) when its total is nonzero. So
    the key invariant (keys within `models` plus the sentinel) holds by
    construction, and so does the sum invariant: nothing is dropped but a zero
    sentinel."""
    settled: dict[str, TokenUsage] = {}
    for model in models:
        bucket = buckets.get(model)
        if bucket is not None and model not in settled:
            settled[model] = bucket
    stray = TokenUsage()
    for key, bucket in buckets.items():
        if key is None or key not in settled:
            stray.add(bucket)
    if any(stray.to_dict().values()):
        settled[UNATTRIBUTED_MODEL] = stray
    return settled


def add_to_bucket(
    buckets: dict[str | None, TokenUsage], model: str | None, usage: TokenUsage
) -> None:
    """Add `usage`'s four counts to `buckets[model]` (created on first use)."""
    bucket = buckets.get(model)
    if bucket is None:
        bucket = buckets[model] = TokenUsage()
    bucket.add(usage)


@dataclass
class SessionRecord:
    task_id: str
    role: str  # "dev" | "review"
    status: str  # SessionResult.status
    # resolved adapter identity for the session (#153 phase 1). adapter "" means
    # the record predates identity stamping; adapter set with model "" means the
    # session ran the CLI profile's default model (no explicit model override).
    adapter: str = ""
    model: str = ""
    session_id: str | None = None
    transcript_path: str | None = None
    usage: TokenUsage | None = None
    # the session's parsed result payload, persisted so a durably-saved
    # completed session is actionable on resume, not just forensics
    result_json: dict[str, Any] | None = None
    # the plugin workflow (``<plugin>.<workflow>``) an injected workflow session
    # ran; "" for the primary dev/fix/review sessions. A workflow declares its
    # own role, so a `role="dev"` record is not necessarily the story's dev or
    # fix session — lookups of the attempt's own result skip labeled records
    # (DW-522). "" also for every record written before the field existed.
    label: str = ""
    # the distinct model ids the session was observed to run (TokenUsage.models,
    # first-seen order, main session first), copied by attach_session_usage. ()
    # means none observed OR the CLI is untracked; the journal's session-end row
    # (`models` / `models_unresolved`) carries that distinction. Never the
    # configured `model` above, which keeps its meaning. APPENDED.
    models: tuple[str, ...] = ()
    # the session's usage split per observed model (TokenUsage.by_model, DW-618),
    # copied by attach_session_usage when non-empty; {} when not split. A key may
    # be UNATTRIBUTED_MODEL. Diagnostic: never folded into StoryTask.tokens.
    # APPENDED.
    tokens_by_model: dict[str, TokenUsage] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "task_id": self.task_id,
            "role": self.role,
            "status": self.status,
            "adapter": self.adapter,
            "model": self.model,
            "session_id": self.session_id,
            "transcript_path": self.transcript_path,
            "usage": self.usage.to_dict() if self.usage else None,
            "result_json": self.result_json,
            "label": self.label,
        }
        # written only when observed, so legacy-shaped state stays byte-stable
        if self.models:
            d["models"] = list(self.models)
        if self.tokens_by_model:
            d["tokens_by_model"] = {
                model: usage.to_dict() for model, usage in self.tokens_by_model.items()
            }
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SessionRecord":
        usage = d.get("usage")
        raw_models: object = d.get("models")
        models: tuple[str, ...] = ()
        if isinstance(raw_models, list):
            items = cast(list[object], raw_models)
            if all(isinstance(m, str) for m in items):
                models = tuple(cast(list[str], items))
        return cls(
            task_id=d["task_id"],
            role=d["role"],
            status=d["status"],
            adapter=str(d.get("adapter", "")),
            model=str(d.get("model", "")),
            session_id=d.get("session_id"),
            transcript_path=d.get("transcript_path"),
            usage=TokenUsage.from_dict(usage) if usage else None,
            result_json=d.get("result_json"),
            label=str(d.get("label", "") or ""),
            models=models,
            tokens_by_model=_tokens_by_model_from(d.get("tokens_by_model")),
        )


def _tokens_by_model_from(raw: object) -> dict[str, TokenUsage]:
    """Rehydrate `SessionRecord.tokens_by_model`: a mapping of model id to a
    `TokenUsage.to_dict` shape. Tolerant like `models`: a non-dict reads as {}
    and an entry whose key is not a str, whose value is not a dict, or whose
    counts do not parse is skipped — the split is diagnostic, never a load
    fault."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, TokenUsage] = {}
    for model, value in cast(dict[object, object], raw).items():
        if not isinstance(model, str) or not isinstance(value, dict):
            continue
        try:
            out[model] = TokenUsage.from_dict(cast(dict[str, Any], value))
        except (TypeError, ValueError, OverflowError):
            continue
    return out


def result_mapping(result_json: dict[str, Any] | None) -> dict[str, Any]:
    """Return the original result dictionary, or an empty dictionary otherwise.

    SessionRecord.from_dict rehydrates result_json unchecked, and third-party
    adapters may return non-dictionaries despite the declared contract. The
    first-party generic adapter already rejects such documents at its reader.
    Keep the narrow annotation to catch incorrect arguments statically; the
    runtime guard covers those untrusted producers (DW-206/DW-207).

    Consumers use the existing empty-document channel for these reads, without
    adding an error or event. This replaces falsiness-only `result_json or {}`
    reads, which raised on truthy non-dictionaries. The raw session document
    remains available to validators with their own shape-refusal channels.

    Preserve dictionary identity so downstream reconciliation can mutate the
    same document, including the review loop's normalized local value. Empty
    dictionaries also retain identity; their field reads answer just as the old
    empty substitute did. No caller's document is copied or rewritten here.
    """
    if isinstance(result_json, dict):
        return result_json
    return {}


def _rebased_on(path: str | None, root: Path) -> str | None:
    """One persisted spec path, re-anchored on `root`; absolute values pass through.

    Split out so `StoryTask.rebase_spec_paths_on` states the rule once per field
    without repeating the guard, and so the guard itself is unmissable: the
    is-absolute test is what keeps an out-of-mount spec (persisted verbatim by
    `_serialized_worktree_path`) from being joined onto a root that does not
    contain it.
    """
    if not path or Path(path).is_absolute():
        return path
    return str(root / path)


def _bookkeeping_ledger_from(raw: object) -> dict[str, Any] | None:
    """Rehydrate `StoryTask.bookkeeping_ledger` from state.json: exactly
    ``{"baseline": <str>, "added": <bool>, "shas": [<str>, ...]}``. Anything else —
    a pre-upgrade absent key, or a shape a hand edit mangled — reads as "no
    record", which only ever re-enables the conservative pre-bookkeeping paths
    (a restore that skips, a gate that counts the ledger, a preserve that parks)."""
    if not isinstance(raw, dict):
        return None
    record = cast(dict[object, object], raw)
    baseline = record.get("baseline")
    added = record.get("added")
    shas = record.get("shas")
    if (
        not isinstance(baseline, str)
        or not baseline
        or not isinstance(added, bool)
        or not isinstance(shas, list)
        or not all(isinstance(sha, str) and sha for sha in shas)
    ):
        return None
    return {"baseline": baseline, "added": added, "shas": [str(sha) for sha in shas]}


def _baseline_artifacts_from(raw: object) -> dict[str, list[int] | None] | None:
    """Rehydrate `StoryTask.baseline_artifacts` from state.json: a mapping of
    path -> `[mtime_ns, size]` or `None`. Anything else — a pre-upgrade absent
    key, or a shape a hand edit mangled — reads as "no snapshot", on which the
    artifact-only receipt refuses rather than guesses."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, list[int] | None] = {}
    for key, value in raw.items():
        if value is None:
            out[str(key)] = None
        elif (
            isinstance(value, list)
            and len(value) == 2
            # `bool` is an `int`; a `[true, 42]` is a mangled record, not a fingerprint
            and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        ):
            out[str(key)] = [value[0], value[1]]
        else:
            # Never `int(...)` a value here: a `["bad", 42]` or `[null, 42]` must
            # read as "no snapshot", not raise out of `from_dict` and keep the
            # whole run state — and `bmad-loop resume` — from loading.
            return None
    return out


def _store_topology_from(raw: object) -> dict[str, str | None]:
    """Rehydrate `RunState.store_topology`: string keys to string-or-null values,
    copied exactly. Absent or null reads as `{}` (nothing recorded). Any other shape
    never raises out of `from_dict`, and never reads as "nothing recorded" either:
    it becomes ``{"unreadable": <type>}``, which no classified topology equals, so
    resume refuses it as a changed store instead of skipping the check."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        items = cast("dict[object, object]", raw)
        out: dict[str, str | None] = {}
        for key, value in items.items():
            if not isinstance(key, str) or not (value is None or isinstance(value, str)):
                break
            out[key] = value
        else:
            return out
    return {"unreadable": type(raw).__name__}


def _identity_record_from(raw: object) -> tuple[int, int] | None:
    """Rehydrate a mint-time root identity record (DW-446) from state.json: a
    two-int ``[st_dev, st_ino]`` list. A pre-upgrade absent key, ``null``, or any
    other shape reads as "no record" — on which every pin refuses rather than
    degrading to an unpinned open — and never raises out of ``from_dict``."""
    if not isinstance(raw, list):
        return None
    items: list[object] = list(raw)
    # `bool` is an `int`; a `[true, 42]` is a mangled record, not an identity
    ints = [v for v in items if isinstance(v, int) and not isinstance(v, bool)]
    if len(items) == 2 and len(ints) == 2:
        return (ints[0], ints[1])
    return None


def _identity_record_to(record: tuple[int, int] | None) -> list[int] | None:
    return None if record is None else [record[0], record[1]]


@dataclass(frozen=True)
class TicketBinding:
    """tickets mode only: the ticket-tree identity a unit was dispatched for,
    captured from ``tickets.py find`` when the ticket is picked and persisted on
    its :class:`StoryTask` so a resume never re-resolves it.

    ``ref`` is the unit key (``E.M``); ``id`` the entry id as text; ``epic_slug``
    the epic folder (``epic-<x>``) and ``epic_id`` its id in the initiative table
    (``""`` when the initiative does not list it). ``plan`` is the absolute plan
    path ``find`` names, which may not exist before the first build. The
    checkpoint flags and ``hitl`` are the entry's, as picked."""

    ref: str
    id: str
    epic_slug: str
    epic_id: str
    title: str
    plan: str
    risk: str
    refined: bool
    plan_checkpoint: bool
    done_checkpoint: bool
    hitl: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "id": self.id,
            "epic_slug": self.epic_slug,
            "epic_id": self.epic_id,
            "title": self.title,
            "plan": self.plan,
            "risk": self.risk,
            "refined": self.refined,
            "plan_checkpoint": self.plan_checkpoint,
            "done_checkpoint": self.done_checkpoint,
            "hitl": self.hitl,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TicketBinding":
        return cls(
            ref=str(d["ref"]),
            id=str(d.get("id", "")),
            epic_slug=str(d.get("epic_slug", "")),
            epic_id=str(d.get("epic_id", "")),
            title=str(d.get("title", "")),
            plan=str(d.get("plan", "")),
            risk=str(d.get("risk", "")),
            refined=bool(d.get("refined", False)),
            plan_checkpoint=bool(d.get("plan_checkpoint", False)),
            done_checkpoint=bool(d.get("done_checkpoint", False)),
            hitl=bool(d.get("hitl", False)),
        )


def _ticket_binding_from(raw: object) -> TicketBinding | None:
    """A persisted binding, or None for an absent one. A present value that is not
    a mapping is a corrupt state file: refuse it rather than drop the binding."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"ticket binding must be an object, got {type(raw).__name__}")
    return TicketBinding.from_dict(cast("dict[str, Any]", raw))


@dataclass
class StoryTask:
    story_key: str
    epic: int
    phase: Phase = Phase.PENDING
    attempt: int = 0
    review_cycle: int = 0
    # count of review rounds granted *solely* because a completed round finalized
    # the story (status: done) yet still set `followup_review_recommended: true`.
    # Bounded by limits.max_followup_reviews: once spent, the next such round
    # force-converges (verify → refile the recommendation to the ledger → commit)
    # rather than burning another cycle. Reset to 0 by runs.rearm_escalation so a
    # human-resolved re-drive gets a fresh damping budget. Survives the round-trip.
    followup_reviews_spent: int = 0
    # Session-id namespace rollovers performed when an escalated task is reopened
    # while its attempt budget resets to 0. This happens in `runs.rearm_escalation`
    # and in the sweep engine's ESCALATED restart arms. The next dispatch bumps the
    # attempt back to 1, so without a discriminator the re-minted session task_id is
    # byte-equal to a record the ABANDONED attempt already appended to the
    # append-only `sessions` list. Feeds
    # `engine._session_task_id`, which emits the suffix only above zero, so every
    # id already on disk stays byte-identical across the upgrade. `task.sessions`
    # is deliberately NOT cleared when a task is reopened: the run-dir audit trail
    # it indexes is read by a later resolve cycle.
    generation: int = 0
    # How much of the append-only `sessions` list an accepted escalation resolution
    # already covered: a LENGTH, i.e. an index INTO `task.sessions`, not a count of
    # escalations and not a generation number. `resolve._gather_escalations` shows only
    # the escalations recorded by sessions at or after this position, so a second
    # resolve cycle does not re-present entries the human already disambiguated
    # (DW-11). Stamped in `runs.rearm_escalation`, and only when its caller passes
    # `resolution_recorded=True` — a re-arm that accepted nothing must not advance it,
    # or escalations nobody answered become invisible forever. `record_session` is the
    # sole mutation of `sessions` in `src/`, and a re-arm deliberately does NOT clear
    # the list, which is what makes a length stable across cycles. 0 = nothing answered
    # yet, which is also what a pre-upgrade `state.json` deserializes to (unfiltered,
    # the pre-DW-11 behavior).
    escalations_resolved_upto: int = 0
    # set from the bmad-build-auto session's `followup_review_recommended`
    # frontmatter (PR #2505): when True and review.trigger = "recommended", the
    # orchestrator runs a follow-up review pass (bmad-build-auto re-invoked on the
    # done spec); otherwise it skips it.
    followup_review_recommended: bool = False
    # A timeout salvage verified this product but could not refile its follow-up
    # over an unreadable ledger. Resume retries that current review's salvage,
    # including authoritative verification, instead of rebuilding the attempt.
    salvage_refile_pending: bool = False
    # Wall-clock time (`time.time()`) the latest `pre_commit_gate` workflows of
    # this unit began, stamped just before they run and persisted by the
    # COMMITTING save, so a resumed `pre_commit` hook (which never re-runs the
    # gate) still sees when the gate pass it enforces started. 0.0 = never
    # stamped, including a task persisted before the stamp existed.
    gate_started_at: float = 0.0
    # Sweep migration recovery format. 0 is a pre-upgrade task whose restart
    # keeps the legacy reset-and-reread behavior; 1 requires the run-owned
    # baseline/manifest (and, by phase, rewrite/result) records.
    migration_recovery_format: int = 0
    # True only when the migration publisher itself armed the run-scoped ledger
    # doubt. A later successful idempotent replay may release that doubt, but
    # must never release one inherited from another sweep phase.
    migration_ledger_doubt_owned: bool = False
    # DW-405/407: whether the migrate task's latest escalation left from
    # COMMITTING. ESCALATED erases the prior phase, and TRIAGE_VERIFY
    # escalations carry the same marker and records, so this durable fact, read
    # together with phase ESCALATED, grants a cycle-one resume the idempotent
    # commit-tail retry. Re-stamped on every migrate escalation (a re-arm to
    # PENDING may leave it set until then); pre-upgrade tasks default to no retry.
    migration_commit_escalated: bool = False
    # DW-429: whether the migrate task's latest escalation refused a READABLE
    # rival ledger (a live value the restore would have overwritten). ESCALATED
    # erases the prior phase and a rival is byte-indistinguishable from a
    # session's partial rewrite, so this durable fact tells the generic
    # ESCALATED restart to put the observed rival back after its reset instead
    # of hard-resetting it away. Re-stamped on every migrate escalation, cleared
    # when that restart leaves ESCALATED; pre-upgrade tasks default to no keep.
    migration_ledger_rival: bool = False
    # DW-436: whether the migrate task's validation-retry leg rejected a
    # rewrite in the current attempt. That leg leaves TRIAGE_VERIFY with the
    # marker but no rewrite record, the same shape as a corrupt record set, so
    # this durable fact tells a marked TRIAGE_VERIFY resume to restore the
    # baseline snapshot and redispatch instead of escalating. Set before the
    # retry leg's reset, cleared on each redispatch and when a restart leaves
    # for PENDING, re-stamped False on every migrate escalation; pre-upgrade
    # tasks default to no latch (today's fail-closed escalation).
    migration_rewrite_rejected: bool = False
    # DW-646: digest of the ledger an UNCHARGED migration pause (env-fault,
    # parked, no-work, hook-channel-silent) left behind — ``"absent"`` for a
    # deleted ledger, else ``"sha256:<hex>"``. Those pauses fire before any
    # restore, so the session's rewrite stays live; an ESCALATED resume whose
    # live ledger still matches this digest (no commit since changed it) puts the
    # pre-migration baseline back by compare-and-set instead of refusing.
    # Set by the uncharged arms only, cleared on each redispatch and when the
    # restart leaves ESCALATED; pre-upgrade tasks default to no latch.
    migration_uncharged_rewrite: str | None = None
    # DW-317: stable identity of one migration completion, minted fresh in the
    # same save that records DONE (a re-migration mints a new one). Hooks see it
    # as ``ctx.delivery_id`` / ``BMAD_LOOP_DELIVERY_ID`` to deduplicate the
    # at-least-once ``post_migrate`` delivery. None = pre-upgrade/no completion.
    migration_delivery_id: str | None = None
    # True from that DONE save until the ``sweep-migrated`` row is journaled and
    # ``post_migrate`` has returned; a cycle-one resume replays while it is set.
    migration_delivery_pending: bool = False
    # The ``sweep-migrated`` row's counts (converted / entries_now / open_now),
    # persisted with the identity so a replay needs no migrate-* record reads.
    migration_delivery_counts: dict[str, int] | None = None
    reserved_repos: tuple[str, ...] = ()
    code_repos: dict[str, dict[str, str]] = field(default_factory=dict)
    # Saved with a session until its unassigned checkouts have been compared.
    pending_bystanders: dict[str, dict[str, Any]] = field(default_factory=dict)
    baseline_commit: str | None = None
    # untracked, non-ignored paths present at baseline capture (repo-relative
    # posix). On rollback only paths NOT in this set are removed, so files the
    # user already had on disk are never deleted. None = pre-upgrade run (no
    # snapshot); rollback then removes no untracked files at all.
    baseline_untracked: list[str] | None = None
    # Attempt-start fingerprints (`[st_mtime_ns, st_size]`, or None when the entry
    # was listed but could not be measured) of every IGNORED entry under
    # `implementation_artifacts`, keyed by repo-relative posix path — the baseline
    # the bundle path's artifact-only receipt (DW-273) measures ownership against,
    # since ignored paths have no git baseline of their own. Stamped beside the
    # pair above at every genuinely new attempt, cleared with them. None = no
    # snapshot (a story task, a pre-upgrade run, or a capture that degraded), on
    # which the receipt refuses.
    baseline_artifacts: dict[str, list[int] | None] | None = None
    # Deferred-work bookkeeping is persisted before its readers land so an older
    # state.json remains resumable throughout the forward-port.  The nullable
    # snapshot text and its captured flag are deliberately separate: None means
    # "no ledger existed", while False means "no snapshot was taken".
    # A `_digest_of` sha256, or `engine._UNREADABLE_LEDGER_DIGEST` when the
    # baseline read was refused by the OS (DW-258): still a `str`, but not a
    # digest — `engine._ledger_changed_since_baseline` reads it as "unknown".
    baseline_ledger_digest: str | None = None
    pre_harvest_ledger: str | None = None
    pre_harvest_ledger_captured: bool = False
    # Digest of the last ledger state THIS engine left on disk: the snapshot's
    # own text at capture, refreshed to the post-append bytes once the harvest
    # writes. It is the compare-and-set anchor `_restore_ledger` uses to tell
    # its own retractable write from a concurrent writer's (#286), which is why
    # it is persisted rather than kept in memory: a crash replay must be able to
    # recognize the dead attempt's append still sitting on disk.
    post_engine_ledger_digest: str | None = None
    harvest_wrote_ledger: bool = False
    ledger_changed_before_harvest: bool = False
    # The engine's own ledger bookkeeping commits above `baseline_commit` (#772):
    # ``{"baseline": <sha it was minted on>, "added": <ledger absent from that
    # baseline's tree>, "shas": [<commit sha>, ...]}``. Saved BEFORE each commit so a
    # crash can only leave a record without its commit, never the reverse. It is
    # SELF-INVALIDATING — read it through `bookkeeping_for_baseline()`, which drops it
    # the moment `baseline_commit` moves, so no baseline reset site has to clear it.
    bookkeeping_ledger: dict[str, Any] | None = None
    # JSON-native containers only; callers persist these through state.json.
    harvested_deferrals: list[dict[str, Any]] = field(default_factory=list)
    bundle_closes_intended: list[str] = field(default_factory=list)
    # The date (YYYY-MM-DD) the post-merge bundle close carry stamps on the main
    # ledger, persisted before its first write so a replay on a later day proves
    # and commits the close that carry wrote rather than one dated today. "" until
    # the first carry pass.
    bundle_close_carry_date: str = ""
    # Deferred-work ids a story DECLARED it closes (`closes_deferred:`), recorded at
    # the commit boundary. Same ledger, same isolation problem: a gitignored path
    # never merges out of the unit worktree, so the flip has to be re-applied.
    story_closes_intended: list[str] = field(default_factory=list)
    # The seeded deferred-work ledger's text as provisioning laid it into this
    # unit's worktree (DW-375), or None when no ledger seed was nominated (a
    # tracked or out-of-tree ledger, or one the main checkout does not carry).
    # Success-path teardown diffs the worktree ledger against it and journals
    # whatever the engine-recorded writes above do not explain; persisted, like
    # `pre_harvest_ledger`, so a resume replaying the merge still has it.
    ledger_seed_text: str | None = None
    # Every tracked hook config provisioning rewrote AND pinned skip-worktree in
    # this unit's worktree (DW-368): worktree-relative path -> {"dialect", "text"},
    # the text being exactly what was written. The pin hides a story's own edit to
    # that file from `git add -A`, so success teardown compares the file on disk
    # with this record (relay hooks ignored) and pauses instead of discarding an
    # edit. A fresh provision overwrites it; persisted so a resume re-checks it.
    pinned_config_rewrites: dict[str, dict[str, str]] = field(default_factory=dict)
    # The sprint-status stage `_post_dev_state_sync` REQUESTED for this story, or
    # None when it never ran (sweep bundles, stories mode, the legacy path). Same
    # isolation problem as the ledger payloads above, one file over: under
    # `isolation = "worktree"` that advance lands on the unit worktree's board,
    # which for a gitignored board is a seeded copy shielded from the unit commit,
    # so the post-merge carry has to re-apply it. Latest-wins — a scalar, not a
    # list, because the board holds one stage per story and only the accepted
    # attempt's stage can ever be carried.
    board_advance_intended: str | None = None
    # Index of the append-only primary dev SessionRecord whose initial decision or
    # later verify-repair result durably returned PROCEED. Attempt numbers can be
    # reused after a human re-arm, so the exact record occurrence is the acceptance
    # identity; None is legacy/unarmed.
    accepted_dev_session_index: int | None = None
    # Session task_id (story, `dev`, attempt, generation) of the dev attempt a RETRY
    # decision rejected, persisted in that decision's DEV_VERIFY save and cleared
    # by the next attempt's DEV_RUNNING save (DW-617). DEV_VERIFY + spec_file is
    # otherwise the spec-approval resume shape, so a host loss in the retry window
    # would review the rejected attempt. Keyed on the attempt identity, not a
    # flag: an attempt bump or a generation-bumping re-arm leaves it stale.
    rejected_dev_task_id: str = ""
    harvest_carry_commit_pending: bool = False
    isolated_ledger_carried: bool = False
    # Publication evidence is independent of the artifact-only receipt. None
    # means legacy/unarmed; an empty baseline proves all paths were absent.
    artifact_baseline: dict[str, str] | None = None
    artifact_destination: str | None = None
    # Exact ignored source bytes accepted by deterministic verification, as
    # relpath -> sha256. Separate from ``artifact_baseline`` (destination
    # overwrite authority) and ``artifact_payload`` (frozen replay bytes).
    # None means legacy/unarmed or an acceptance whose binding was refused; an
    # empty mapping proves the accepted selection contained no ignored files.
    artifact_source_digests: dict[str, str] | None = None
    # Git-clean-filter-normalized blob ids accepted for every tracked or
    # pending-tracked declared deliverable. These authorize only the exact
    # staged bytes at the final commit boundary; modes remain Git's concern.
    # None means legacy/unarmed or an incomplete/refused binding, while an
    # empty mapping proves the accepted selection contained no Git deliverables.
    artifact_tracked_source_oids: dict[str, str] | None = None
    # Stable owner of both accepted-source maps. Session-list indexes are
    # append-only, unlike attempt/cycle counters after a human re-arm. The
    # identity is persisted before source bytes are read so a crash in that
    # window cannot replay the same accepted result and mint new authority.
    artifact_acceptance_identity: str | None = None
    artifact_payload: dict[str, str] | None = None
    artifact_publication_complete: bool = False
    # Durable authority for one target-side integration attempt.  The append
    # journal is allowed to lose a torn final record, so it cannot be the source
    # of truth for crash replay.  This JSON-native receipt is saved atomically
    # before Git may move the target ref.  Its operation identity is coupled to
    # Git's reflog action; ``old_revision``/``new_revision`` are filled from that
    # ref update after it is observed.  An optional ``precheck_tree`` holds the
    # tree oid of the verified pre-check candidate (sweep bundles on a moved
    # target), asserted against the landed tree on live and replayed merges.
    # None is legacy/no active integration.
    integration_attempt: dict[str, Any] | None = None
    # The target SHA the unit's worktree was cut from. Stamped once, only while
    # None, by `WorktreeFlow.run_isolated` and never re-stamped per attempt
    # (contrast ``baseline_commit``, which every dev attempt re-stamps). NOT cleared
    # by `release_mount_owned_state`: it is the dispatch fact a later worker pin
    # relies on, and a re-cut at a newer target keeping the older base is only
    # conservative.
    dispatch_base: str | None = None
    # The last composed integration candidate
    # ``{target_before, candidate_sha, composed_at, verify, verify_ok}``. Saved
    # before the target moves (write-ahead), so a replay can tell a landed
    # candidate from an unlanded one. Its worktree path is derived, never stored.
    integration_candidate: dict[str, Any] | None = None
    spec_file: str | None = None
    # The spec owned by the current/last dispatched dev attempt. Unlike
    # ``spec_file`` (the accepted/result artifact), this is bound before launch
    # so recovery can identify an attempt's lifecycle-only residue after a crash.
    dispatched_spec_file: str | None = None
    # Byte-exact input contents of ``dispatched_spec_file`` for the current retry
    # chain. The JSON representation is base64, so CRLF and non-UTF-8 bytes survive
    # a crash/resume round-trip. The chain's first bound input is retained across
    # fixable repairs, then restored before a fresh-baseline retry; in a resolved
    # re-drive this is the operator-corrected spec, so child-authored body edits can
    # never become the retained correction. Cleared after successful commit. None =
    # unbound attempt, retired chain, or legacy state.
    dispatched_spec_snapshot: bytes | None = None
    # The current chain's fresh-baseline bind found no recorded spec (no
    # ``spec_file``, no binding), so a resolved re-drive has no operator bytes to
    # retain and a fixable repair binds the spec the chain created, as a plain
    # chain does (#860). False = bound, degraded, or legacy state (fail closed).
    dispatched_spec_absent: bool = False
    commit_sha: str | None = None
    # the external, human-only actions this story still owes when it parks at
    # Phase.AWAITING_OPERATOR — one free-text instruction per entry, as the dev
    # session enumerated them in the spec's `operator_actions:` frontmatter.
    # Plain strings in v1: a per-action deterministic `check:` command is a
    # deliberate v2 question, and strings-now/objects-later is the cheaper
    # migration than the reverse. Empty on every other phase: owing at least one
    # action is what selects AWAITING_OPERATOR over DONE when the park path picks
    # a committing story's final phase. That choice is the only enforcement —
    # nothing validates this field on load or on write, so a task carrying the
    # phase with no actions is unreachable rather than rejected. Survives the
    # resume serialization round-trip (it is the durable record of what the human
    # owes, and nothing re-derives it once the session that wrote the spec is
    # gone).
    operator_actions: list[str] = field(default_factory=list)
    defer_reason: str | None = None
    # where the environment fault behind this task's escalation was detected
    # (DW-523), one of `ENV_FAULT_SITES`; None = the escalation (if any) is not an
    # environment fault. Set by `Engine._escalate_env` (directly, or through
    # `Engine._escalate_outcome` for a verify env fault) and, for a
    # `probe:dispatch:<role>` site on a NON-escalated task paused at
    # `PAUSE_ENVIRONMENT`, by `Engine._pause_environment`; cleared by
    # `runs.rearm_escalation` and `runs.adopt_escalated_branch` — a re-armed
    # story starts with no fault on record — and by a resume whose re-probe
    # passes (`Engine._take_env_dispatch_pause`). Survives the resume round-trip.
    env_fault_site: str | None = None
    # the recovery ref this attempt's work was parked on by the last auto-rollback
    # — an `attempt-preserve/*` branch (commits above baseline) or, when the tree
    # was also dirty, the `refs/attempt-preserve-dirty/*` snapshot, which is
    # parented at the attempt's HEAD and therefore subsumes the branch (last
    # writer wins, so one `git merge --no-edit <ref>` recovers the whole attempt
    # — unless `preserve_partial` is set). Set by RecoveryFlow, cleared at the top
    # of every auto-rollback so it can never name a *previous* attempt's ref; read
    # by `_defer` (notification), projected into `status`, and — once verified
    # against git — named in the retry dev prompt (#777). None = the last
    # auto-rollback parked nothing (no commits above baseline and a clean or
    # uncapturable tree, or the ref failed to take). Isolation-INDEPENDENT: a unit
    # worktree's own dev-retry rollback parks on the same shared refs, so a
    # deferred isolated unit can carry BOTH a kept-failed branch (the final
    # attempt) and a preserve_ref (an earlier, rolled-back one) — `_defer` names
    # both. The unit branch itself is never written here: a live branch is not a
    # parked snapshot. Not cleared on success — a mid-retry rollback's breadcrumb
    # stays readable. Survives the resume serialization round-trip.
    preserve_ref: str | None = None
    # set when the auto-rollback's *worktree* snapshot was attempted and raised
    # (journalled `attempt-worktree-preserve-failed`), so `preserve_ref` names an
    # `attempt-preserve/*` commits branch ALONE and the reset that followed
    # discarded the uncommitted half. False both when the snapshot succeeded (the
    # dirty ref subsumes the branch) and when the tree was clean (nothing to
    # capture, so the commits branch IS the whole attempt) — the ref name alone
    # cannot tell those apart, which is why this is recorded rather than derived.
    # Cleared with `preserve_ref`. Survives the resume serialization round-trip.
    preserve_partial: bool = False
    # provenance of `preserve_ref`, the one input the retry dev prompt's pointer
    # at it cannot get from git (#777, `recovery_flow.retry_preserve_paragraph`):
    # True when the auto-rollback that cleared the previous ref ran after a dev
    # session of the current attempt was dispatched — a recorded session, or a
    # durable DEV_RUNNING that a hard stop or crash mid-session left without one
    # (`Engine._dev_attempt_dispatched`) — so whatever it parks is that attempt's
    # work. False when neither holds — a resolve re-drive resets a tree no
    # dispatched attempt produced — and set back to False by `SweepEngine.
    # _reset_superseded_bundle_state`, which keeps a superseded bundle's ref
    # (clearing the name would orphan the work) that shares this task's run, key
    # and baseline. Positive evidence
    # only: a state.json written before this field loads False, so an unproven ref
    # is never offered. Reset with `preserve_ref`. Survives the resume
    # serialization round-trip.
    preserve_from_attempt: bool = False
    # set by runs.rearm_escalation: this task was re-armed out of ESCALATED for a
    # clean rebuild against the corrected spec (not a failed attempt). Lets the
    # resume-time manual-recovery notice describe the real cause; cleared once the
    # rebuild proceeds. Survives the resume serialization round-trip.
    rearmed: bool = False
    # latched True for the lifetime of a resolved-escalation re-drive (set when
    # _finish_inflight re-drives a `rearmed` task, cleared once the corrected spec
    # is committed). While set, every rollback preserves the BMAD artifact folders'
    # tracked content, so a mid-re-drive retry/defer reset can't silently revert
    # the human correction. Survives the resume serialization round-trip.
    resolved_redrive: bool = False
    # stories mode only: set when a spec_checkpoint story's plan-halt leg verified
    # (spec at ready-for-dev) and the run paused for human plan review. On resume
    # StoriesEngine._resume_after_dev_verify reads it to re-drive the implement leg
    # (rather than the base review+commit) and clears it. Survives the round-trip.
    plan_checkpoint_pending: bool = False
    # stories mode only: the durable "a human plan review is still owed" obligation
    # for a spec_checkpoint story. Latched at the story's first (leg-1) dispatch —
    # BEFORE the session runs and keyed off the entry's spec_checkpoint flag, not
    # the leg's on-disk status or result — so it survives a crash, a non-fixable
    # retry, or a skill that overran `Halt after planning.`, none of which the
    # on-disk-status-keyed _plan_halt_leg / result-keyed plan_checkpoint_pending
    # carry across. Cleared ONLY when a plan-review pause actually raises (the
    # obligation is discharged). While set after a dev leg that did not itself pause,
    # StoriesEngine pauses before commit so the story can never commit un-reviewed.
    plan_review_owed: bool = False
    # stories mode only: the fixed slug ("unresolved" / "ambiguous") of a pre-planning
    # halt sentinel this task was detected as — recorded at detection time (pick-time
    # wedge or post-dev read-back), NOT re-derived from the spec_file basename at
    # re-arm. runs.rearm_escalation deletes a sentinel only when this is set, so a real
    # story spec that merely happens to be named `<key>-unresolved.md`, or a
    # non-sentinel escalation whose spec matches the convention, is status-flipped and
    # kept, never deleted. "" = not a sentinel. Survives the round-trip.
    sentinel_kind: str = ""
    # intent-gap patch-restore re-drive (BMAD-METHOD #2564): a repo-relative-or-
    # absolute path to the patch file bmad-build-auto saved of the reverted attempt.
    # Latched by runs.rearm_escalation when the human confirms the attempted reading
    # was correct; the engine re-applies it onto the baseline after every reset of
    # the re-drive so the re-driven session resumes review (step-04) on the restored
    # diff, and clears it once the corrected work commits. None = ordinary
    # from-scratch re-drive. Survives the resume serialization round-trip.
    restore_patch: str | None = None
    # Latched by runs.adopt_escalated_branch (`bmad-loop resolve --adopt-branch`,
    # DW-386): the operator vouched for an ESCALATED task's kept worktree branch, so
    # the task was moved straight to COMMITTING. On resume, _finish_inflight's
    # COMMITTING arm reads it to flip the spec to its terminal status and mirror the
    # board before the ordinary finalize/merge. Cleared by _finalize_commit_phase on
    # success, by runs.rearm_escalation, and by every re-escalation (Engine._escalate
    # and WorktreeFlow.escalate_unit), so an ESCALATED task never carries it.
    # Survives the resume serialization round-trip; deliberately absent from
    # `documents.py`'s `--json` projection (schema 1).
    adopt_pending: bool = False
    # Latched by runs.rearm_for_reverify (`bmad-loop resolve --reverify`, DW-522): the
    # operator fixed the environment and asked for the kept attempt product (HEAD plus
    # the dirty tree) to be re-verified, so the task was moved straight to DEV_VERIFY
    # without a dev session. The value names the phase the story was re-armed FROM —
    # "deferred" or "escalated" — which `escalation.decide_reverify` reads to choose
    # between DEFER and PAUSE on a failing replay. Any non-empty value means a replay
    # is pending: an unknown value is kept raw rather than dropped, so a state.json
    # from a newer version fails closed (replay, never a silent dev re-drive). ""
    # = no reverify pending. Survives the resume serialization round-trip;
    # deliberately absent from `documents.py`'s `--json` projection (schema 1).
    reverify_from: str = ""
    # Set by Engine._resume_reverify when a `resolve --reverify` replay PROCEEDs
    # (DW-527): the replay's origin ("deferred" / "escalated"), kept after
    # `reverify_from` is spent so a host death mid-review/fix of that continuation
    # can re-latch the replay. Read by `_finish_inflight`'s post-replay arm, which
    # re-verifies the kept tree instead of letting resume-restart roll it back.
    # Cleared by every non-PROCEED replay decision and by every re-arm out of a
    # terminal phase (runs.rearm_escalation, rearm_for_reverify, adopt_escalated_branch),
    # so a later re-drive's crash still restarts. "" = no replay continuation.
    # Survives the resume serialization round-trip; deliberately absent from
    # `documents.py`'s `--json` projection (schema 1).
    reverify_replayed: str = ""
    # sweep bundles only: the deferred-work ids this task closes and the
    # rendered intent file handed to dev sessions
    dw_ids: list[str] = field(default_factory=list)
    bundle_file: str | None = None
    # worktree-isolation mode only (scm.isolation = "worktree"): the unit's
    # mounted worktree dir and branch, recorded so a paused/crashed run can
    # reconstruct or discard the in-flight worktree on resume.
    worktree_path: str = ""
    # The mount's mint-time identity, ``(st_dev, st_ino)`` (DW-446): recorded by
    # `worktree_flow.run_isolated` beside `worktree_path` before any session runs,
    # and cleared wherever `worktree_path` is. The mount writers'
    # `runs.mount_root_identity` compares the mount they open against it, so a
    # mount — or an ancestor (`worktrees/`, `runs/<id>/`) — swapped for a link to
    # a tree holding a real `<unit>` refuses. None — a pre-upgrade state.json, an
    # unpinnable mount — refuses every pinned mount write until
    # `runs.reconcile_root_identities` backfills it on resume/re-arm. That locked
    # load never overwrites a non-None record, save one exception: a mount that
    # still lstats as a real directory with the same `st_ino` and a renumbered
    # `st_dev` (a reboot/remount) has its `st_dev` re-bound. Deliberately absent
    # from `documents.py`'s `--json` projection (schema 1).
    worktree_identity: tuple[int, int] | None = None
    branch: str = ""
    sessions: list[SessionRecord] = field(default_factory=list)
    tokens: TokenUsage = field(default_factory=TokenUsage)
    # latched the first time this story's cost-weighted spend crossed
    # limits.max_tokens_per_story at a session boundary, so the advisory notice
    # fires once per STORY rather than once per session after the crossing
    # (every later session of an overrunning story is over the cap too). Never
    # cleared: the crossing is a fact about the story's spend, and the raw
    # counts it was computed from stay in `tokens`. Persisted precisely so a
    # resumed run does not re-notify what the pre-pause process already did.
    token_budget_warned: bool = False
    # tickets mode only: the ticket this unit was picked for (TicketsEngine binds it
    # right after registration). None for sprint, stories and sweep units.
    # `status --json` projects it as the task's `ticket` object (additive, schema 1).
    ticket: TicketBinding | None = None
    # tickets mode, shared ticket store only (T2–T4: a store no code checkout
    # carries): the ticket's terminal mark, owed once the unit's code has LANDED on
    # the target — after `finalize_commit` in place, after the merge-back under
    # worktree isolation — because a plan the unit's commit does not carry would
    # otherwise unblock `next`'s dependents of code that is not there yet. Set in
    # `_commit` before the COMMITTING save, so every crash window past it replays
    # the mark on resume; cleared (and saved) only once the mark is made.
    # `ticket_done_pending`: accept (`mark <ref> done`); `ticket_park_pending`: the
    # park's `blocked_reason` (`mark <ref> blocked --blocked <reason>`), "" for none;
    # `ticket_commit_pending`: no mark (`mark_done = "never"`), but a store with its
    # own repository (T3/T4) still owes the commit of the `built` plan the session
    # wrote there, which a T1 unit's own commit would have carried.
    ticket_done_pending: bool = False
    ticket_park_pending: str = ""
    ticket_commit_pending: bool = False
    # tickets mode, T1 store only (tracked in the code checkout): the bound plan's
    # status and the sha256 of its bytes as the COMMITTING save found them, before
    # the commit window marks it `done` (or parks it `blocked`). A resumed window
    # whose mark is a no-op on a plan that reads another status and no longer
    # matches the digest finds it marked since (e.g. by an interrupted earlier
    # window), so a commit failure there names the plan left marked for a commit
    # that does not exist (no bytes are kept to restore it). Assigned by every
    # `_commit` before its COMMITTING save (an adoption's or a resume's later saves
    # keep it); "" when no T1 in-window mark is owed or the plan cannot be read.
    ticket_premark_status: str = ""
    ticket_premark_digest: str = ""
    # Uncharged usage relaunches (#959, `limits.usage_limit_action = "relaunch"`):
    # how many of `attempt` (dev + fix sessions) and `review_cycle` (review
    # sessions) were relaunches of a session that ended on a usage limit or an
    # account StopFailure. The counters still bump on every launch, so session
    # task ids and resume identity are untouched; these refunds are subtracted
    # only in budget checks (`charged_attempts` / `charged_review_cycles`).
    # Invariant: each refund is <= its counter, so every site that resets
    # `attempt` (or `review_cycle`) to 0 zeroes its refund too. Their sum is
    # capped per story by `limits.max_usage_relaunches`.
    dev_usage_relaunches: int = 0
    review_usage_relaunches: int = 0
    # Worked time: wall-clock seconds the engine spent driving this task, banked by
    # the engine through the `clock_*` methods below (which never read a clock;
    # the caller passes `now`). `worked_s` is cumulative across every attempt and
    # generation, like `tokens`; `restart_worked_s` counts only since the work last
    # started over (`clock_restart`). Both are None until the clock first opens:
    # None means untracked (a task recorded before this field existed, or one the
    # engine never drove), never zero. `worked_since` is the wall epoch the open
    # stretch began, set only while the engine drives the task and persisted so an
    # observer can tick the live stretch. The three are written present-only, so
    # legacy-shaped state round-trips byte-stable. Bookkeeping only: nothing routes,
    # gates or completes on them. APPENDED.
    worked_s: float | None = None
    restart_worked_s: float | None = None
    worked_since: float | None = None
    # Dispatch order: 1 + the highest `dispatch_seq` among the run's tasks,
    # stamped once when the engine first dispatches this task and never changed.
    # Isolated units integrate in this order (`RunState.integration_queue`). None
    # = never dispatched, or a task recorded before this field existed; written
    # present-only so legacy-shaped state round-trips byte-stable. APPENDED.
    dispatch_seq: int | None = None
    # Parallel re-cut (`[parallel] recut_attempts`): how many times the coordinator
    # re-cut this unit after its integration candidate conflicted, and the
    # preserve ref of each thrown-away attempt, oldest first. Set only by
    # `recut_placeholder`; None / [] = never re-cut. Both written present-only,
    # like `dispatch_seq`. APPENDED.
    recut_count: int | None = None
    recut_refs: list[str] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL_PHASES

    def recut_placeholder(self, preserve_ref: str) -> StoryTask:
        """The fresh PENDING task a re-cut unit is re-dispatched from.

        It keeps what names the unit (``ticket``, ``dw_ids``, ``bundle_file``,
        ``reserved_repos``)
        and what accrues across every attempt (``tokens``, ``sessions``,
        ``token_budget_warned``, ``worked_s``, ``restart_worked_s``). It counts
        the re-cut (``recut_count``) and appends ``preserve_ref``, where the
        thrown-away attempt is kept, to ``recut_refs``. ``generation`` advances
        past the thrown-away attempt's: ``attempt`` restarts at 0, so the next
        worker's first dev session would otherwise mint a session id
        (`engine._session_task_id`) byte-equal to a carried record, and a crash
        before it records its own result would replay the discarded attempt's
        verdict (`Engine._resumable_session`), as a re-drive's
        ``runs.rearm_escalation`` bump prevents. Everything else is a
        default: no ``dispatch_seq`` (the re-dispatch stamps a fresh, later one),
        no ``dispatch_base``, mount, branch, baseline, commit, integration
        candidate or attempt, and no ledger, harvest or artifact state of the
        thrown-away attempt. The worked-time clock is closed (no
        ``worked_since``)."""
        return StoryTask(
            story_key=self.story_key,
            epic=self.epic,
            ticket=self.ticket,
            dw_ids=list(self.dw_ids),
            bundle_file=self.bundle_file,
            reserved_repos=self.reserved_repos,
            tokens=deepcopy(self.tokens),
            sessions=deepcopy(self.sessions),
            token_budget_warned=self.token_budget_warned,
            worked_s=self.worked_s,
            restart_worked_s=self.restart_worked_s,
            generation=self.generation + 1,
            recut_count=(self.recut_count or 0) + 1,
            recut_refs=[*self.recut_refs, preserve_ref],
        )

    def spend_carry(self) -> dict[str, Any]:
        """What this task has spent so far, as the JSON a re-cut unit's next
        worker run starts from (`RunState.worker_carry`, `apply_spend_carry`):
        ``tokens``, ``sessions`` and ``token_budget_warned``, plus ``worked_s``
        / ``restart_worked_s`` when tracked, and the session-id ``generation``
        the next worker's task mints under (on a re-cut placeholder, one past
        every carried session's). Serialized like `to_dict`."""
        carry: dict[str, Any] = {
            "tokens": self.tokens.to_dict(),
            "sessions": [s.to_dict() for s in self.sessions],
            "token_budget_warned": self.token_budget_warned,
            "generation": self.generation,
        }
        if self.worked_s is not None:
            carry["worked_s"] = self.worked_s
        if self.restart_worked_s is not None:
            carry["restart_worked_s"] = self.restart_worked_s
        return carry

    def apply_spend_carry(self, carry: Mapping[str, Any]) -> None:
        """Start this task from an earlier attempt's spend (`spend_carry`), so
        its token budget and worked time judge every attempt, like a re-drive's,
        and its session ids mint under the carried ``generation``, so no carried
        record matches a session of this task's own attempts. A malformed spend
        field reads as nothing spent; a missing or malformed ``generation``
        raises ``ValueError`` (with no generation to mint under, a carried
        record could be replayed as this task's own result)."""
        generation = carry.get("generation")
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise ValueError(f"spend carry has no valid generation ({generation!r})")
        self.generation = generation
        tokens = carry.get("tokens")
        if isinstance(tokens, dict):
            self.tokens = TokenUsage.from_dict(cast("dict[str, Any]", tokens))
        sessions = carry.get("sessions")
        if isinstance(sessions, list):
            self.sessions = [
                SessionRecord.from_dict(cast("dict[str, Any]", s))
                for s in cast("list[object]", sessions)
                if isinstance(s, dict)
            ]
        self.token_budget_warned = carry.get("token_budget_warned") is True
        self.worked_s = _optional_seconds(carry.get("worked_s"))
        self.restart_worked_s = _optional_seconds(carry.get("restart_worked_s"))

    @property
    def landing_phase(self) -> Phase:
        """The phase a committed unit lands in: AWAITING_OPERATOR while it owes
        operator actions, else DONE. Read off persisted state only, so a resumed
        integration reaches the same verdict the live commit reached."""
        return Phase.AWAITING_OPERATOR if self.operator_actions else Phase.DONE

    @property
    def settled(self) -> bool:
        """No session runs for this task again in this run unless an operator
        re-arms it: terminal, or BUILT (committed, awaiting only integration)."""
        return self.terminal or self.phase is Phase.BUILT

    @property
    def charged_attempts(self) -> int:
        """Dev attempts charged against `limits.max_dev_attempts`: every launch
        minus the uncharged usage relaunches (#959)."""
        return self.attempt - self.dev_usage_relaunches

    @property
    def charged_review_cycles(self) -> int:
        """Review cycles charged against `limits.max_review_cycles`: every launch
        minus the uncharged usage relaunches (#959)."""
        return self.review_cycle - self.review_usage_relaunches

    @property
    def usage_relaunches(self) -> int:
        """Uncharged usage relaunches this story has spent, dev and review
        together: the count `limits.max_usage_relaunches` caps (#959)."""
        return self.dev_usage_relaunches + self.review_usage_relaunches

    def record_session(self, record: SessionRecord) -> None:
        self.sessions.append(record)
        if record.usage:
            self.tokens.add(record.usage)

    def attach_session_usage(self, task_id: str, usage: TokenUsage | None) -> None:
        """Fold usage into the most recent session for `task_id`. Usage is
        best-effort metadata attached after the session itself is saved, so a
        failed usage read never costs the recorded session. Observed
        ``usage.models`` also land on the record's ``models`` when non-empty,
        and ``usage.by_model`` on its ``tokens_by_model`` likewise (never on
        ``self.tokens``)."""
        if usage is None:
            return
        for record in reversed(self.sessions):
            if record.task_id != task_id:
                continue
            if record.usage is None:
                record.usage = usage
                self.tokens.add(usage)
            if usage.models:
                record.models = tuple(usage.models)
            if usage.by_model:
                record.tokens_by_model = dict(usage.by_model)
            return
        raise KeyError(task_id)

    @property
    def clock_is_open(self) -> bool:
        """True while a worked-time stretch is open (`worked_since` is set)."""
        return self.worked_since is not None

    def clock_open(self, now: float) -> None:
        """Open the worked-time clock at wall epoch `now`. The first open
        initialises both totals to 0.0 (from None, "untracked"); an already-open
        clock keeps its stretch start, so a repeated open never loses time."""
        if self.worked_s is None:
            self.worked_s = 0.0
        if self.restart_worked_s is None:
            self.restart_worked_s = 0.0
        if self.worked_since is None:
            self.worked_since = now

    def clock_bank(self, now: float) -> None:
        """Bank the open stretch up to wall epoch `now` into both totals and
        restart the stretch at `now`. A backwards wall step banks nothing (clamped
        at 0). A no-op while the clock is closed."""
        since = self.worked_since
        if since is None:
            return
        delta = max(0.0, now - since)
        self.worked_s = (self.worked_s or 0.0) + delta
        self.restart_worked_s = (self.restart_worked_s or 0.0) + delta
        self.worked_since = now

    def clock_close(self, now: float) -> None:
        """Bank the open stretch up to wall epoch `now`, then close the clock. A
        no-op while the clock is closed."""
        self.clock_bank(now)
        self.worked_since = None

    def clock_restart(self, now: float) -> None:
        """The work started over at wall epoch `now`: bank the open stretch up to
        `now` (so time from before the restart stays out of the fresh figure),
        then zero `restart_worked_s` only; the cumulative `worked_s` keeps every
        earlier attempt. Call it right after `clock_open`. Raises on a
        never-opened clock (a wiring fault, not a state to tolerate)."""
        if self.worked_s is None:
            raise ValueError(f"story {self.story_key!r}: clock_restart on a never-opened clock")
        self.clock_bank(now)
        self.restart_worked_s = 0.0

    def clock_exclude(self, seconds: float) -> None:
        """Subtract `seconds` an adapter measured as not worked (a usage-limit
        wait, a parked human prompt) from both totals, each floored at 0. A
        negative or non-finite figure is ignored, and so is an untracked clock
        (nothing to subtract from)."""
        if not math.isfinite(seconds) or seconds <= 0:
            return
        if self.worked_s is not None:
            self.worked_s = max(0.0, self.worked_s - seconds)
        if self.restart_worked_s is not None:
            self.restart_worked_s = max(0.0, self.restart_worked_s - seconds)

    def clock_discard_open(self) -> None:
        """Close the clock WITHOUT banking the open stretch: for a stretch whose
        end is unknowable (an engine that died with no readable last sign of
        life). The banked totals stand."""
        self.worked_since = None

    def bookkeeping_for_baseline(self) -> dict[str, Any] | None:
        """`bookkeeping_ledger` while it still describes THIS attempt's baseline, else
        None. The record names the baseline it was minted on; once `baseline_commit`
        moves (a new attempt, a re-arm, a mount release that clears it) the recorded
        shas are no longer "above baseline" in any sense a reader may rely on."""
        record = self.bookkeeping_ledger
        if record is None or self.baseline_commit is None:
            return None
        if record.get("baseline") != self.baseline_commit:
            return None
        return record

    def repo_summary(self) -> str:
        def describe(record: dict[str, str]) -> str:
            if record.get("commit") == record.get("base"):
                return "unchanged"
            for key in ("landed", "commit"):
                if record.get(key):
                    return f"{key} {record[key][:10]}"
            return "pending"

        return ", ".join(f"{name} {describe(r)}" for name, r in self.code_repos.items())

    def to_dict(self, mount_project: Path | None = None) -> dict[str, Any]:
        """``mount_project`` anchors the relative spec spellings: see
        :meth:`_serialized_worktree_path`. ``RunState.to_dict`` passes each task's."""
        d: dict[str, Any] = {
            "story_key": self.story_key,
            "epic": self.epic,
            "phase": str(self.phase),
            "attempt": self.attempt,
            "review_cycle": self.review_cycle,
            "followup_reviews_spent": self.followup_reviews_spent,
            "dev_usage_relaunches": self.dev_usage_relaunches,
            "review_usage_relaunches": self.review_usage_relaunches,
            "generation": self.generation,
            "escalations_resolved_upto": self.escalations_resolved_upto,
            "followup_review_recommended": self.followup_review_recommended,
            "salvage_refile_pending": self.salvage_refile_pending,
            "gate_started_at": self.gate_started_at,
            "migration_recovery_format": self.migration_recovery_format,
            "migration_ledger_doubt_owned": self.migration_ledger_doubt_owned,
            "migration_commit_escalated": self.migration_commit_escalated,
            "migration_ledger_rival": self.migration_ledger_rival,
            "migration_rewrite_rejected": self.migration_rewrite_rejected,
            "migration_uncharged_rewrite": self.migration_uncharged_rewrite,
            "migration_delivery_id": self.migration_delivery_id,
            "migration_delivery_pending": self.migration_delivery_pending,
            "migration_delivery_counts": (
                dict(self.migration_delivery_counts)
                if self.migration_delivery_counts is not None
                else None
            ),
            **({"reserved_repos": list(self.reserved_repos)} if self.reserved_repos else {}),
            **({"code_repos": self.code_repos} if self.code_repos else {}),
            **({"pending_bystanders": self.pending_bystanders} if self.pending_bystanders else {}),
            "baseline_commit": self.baseline_commit,
            "baseline_untracked": self.baseline_untracked,
            "baseline_artifacts": self.baseline_artifacts,
            "baseline_ledger_digest": self.baseline_ledger_digest,
            "pre_harvest_ledger": self.pre_harvest_ledger,
            "pre_harvest_ledger_captured": self.pre_harvest_ledger_captured,
            "post_engine_ledger_digest": self.post_engine_ledger_digest,
            "harvest_wrote_ledger": self.harvest_wrote_ledger,
            "ledger_changed_before_harvest": self.ledger_changed_before_harvest,
            "bookkeeping_ledger": deepcopy(self.bookkeeping_ledger),
            "harvested_deferrals": self.harvested_deferrals,
            "bundle_closes_intended": self.bundle_closes_intended,
            "bundle_close_carry_date": self.bundle_close_carry_date,
            "story_closes_intended": self.story_closes_intended,
            "ledger_seed_text": self.ledger_seed_text,
            "pinned_config_rewrites": deepcopy(self.pinned_config_rewrites),
            "board_advance_intended": self.board_advance_intended,
            "accepted_dev_session_index": self.accepted_dev_session_index,
            "rejected_dev_task_id": self.rejected_dev_task_id,
            "harvest_carry_commit_pending": self.harvest_carry_commit_pending,
            "isolated_ledger_carried": self.isolated_ledger_carried,
            "artifact_baseline": deepcopy(self.artifact_baseline),
            "artifact_destination": self.artifact_destination,
            "artifact_source_digests": deepcopy(self.artifact_source_digests),
            "artifact_tracked_source_oids": deepcopy(self.artifact_tracked_source_oids),
            "artifact_acceptance_identity": self.artifact_acceptance_identity,
            "artifact_payload": deepcopy(self.artifact_payload),
            "artifact_publication_complete": self.artifact_publication_complete,
            "integration_attempt": deepcopy(self.integration_attempt),
            "dispatch_base": self.dispatch_base,
            "integration_candidate": deepcopy(self.integration_candidate),
            "spec_file": self._serialized_worktree_path(self.spec_file, mount_project),
            "dispatched_spec_file": self._serialized_worktree_path(
                self.dispatched_spec_file, mount_project
            ),
            "dispatched_spec_snapshot": (
                base64.b64encode(self.dispatched_spec_snapshot).decode("ascii")
                if self.dispatched_spec_snapshot is not None
                else None
            ),
            "commit_sha": self.commit_sha,
            "operator_actions": self.operator_actions,
            "defer_reason": self.defer_reason,
            "env_fault_site": self.env_fault_site,
            "preserve_ref": self.preserve_ref,
            "preserve_partial": self.preserve_partial,
            "preserve_from_attempt": self.preserve_from_attempt,
            "rearmed": self.rearmed,
            "resolved_redrive": self.resolved_redrive,
            "dispatched_spec_absent": self.dispatched_spec_absent,
            "plan_checkpoint_pending": self.plan_checkpoint_pending,
            "plan_review_owed": self.plan_review_owed,
            "sentinel_kind": self.sentinel_kind,
            "restore_patch": self.restore_patch,
            "adopt_pending": self.adopt_pending,
            "reverify_from": self.reverify_from,
            "reverify_replayed": self.reverify_replayed,
            "dw_ids": self.dw_ids,
            "bundle_file": self.bundle_file,
            "worktree_path": self.worktree_path,
            "worktree_identity": _identity_record_to(self.worktree_identity),
            "branch": self.branch,
            "sessions": [s.to_dict() for s in self.sessions],
            "tokens": self.tokens.to_dict(),
            "token_budget_warned": self.token_budget_warned,
            "ticket": self.ticket.to_dict() if self.ticket is not None else None,
            "ticket_done_pending": self.ticket_done_pending,
            "ticket_park_pending": self.ticket_park_pending,
            "ticket_commit_pending": self.ticket_commit_pending,
            "ticket_premark_status": self.ticket_premark_status,
            "ticket_premark_digest": self.ticket_premark_digest,
        }
        # written only once the clock has opened, so legacy-shaped state stays
        # byte-stable and an untracked task reads back as None, not 0
        if self.worked_s is not None:
            d["worked_s"] = self.worked_s
            d["restart_worked_s"] = self.restart_worked_s
            d["worked_since"] = self.worked_since
        # present-only, like the worked-time fields above
        if self.dispatch_seq is not None:
            d["dispatch_seq"] = self.dispatch_seq
        if self.recut_count is not None:
            d["recut_count"] = self.recut_count
        if self.recut_refs:
            d["recut_refs"] = list(self.recut_refs)
        return d

    def _serialized_worktree_path(
        self, path: str | None, mount_project: Path | None = None
    ) -> str | None:
        """Persist a worktree-local spec path relative to its mount PROJECT.

        Both the accepted/result spec and the attempt-owned dispatched spec use
        this one normalization path so their state.json representations cannot
        drift. In-place and outside-mount-project paths remain verbatim.

        A relative spelling is always project-relative (DW-379): ``mount_project`` is
        ``ProjectPaths.rebased(<mount>).project`` — the mount root itself unless the
        project is nested inside ``repo_root`` (then ``<mount>/<offset>``). It
        defaults to ``worktree_path``, which is exactly that answer for the default
        config, so a state.json written before the offset existed keeps its meaning.
        """
        if not path or not self.worktree_path:
            return path
        anchor = mount_project if mount_project is not None else Path(self.worktree_path)
        try:
            # as_posix: persist the relative path with forward slashes so state.json
            # stays portable across OSes (matches the in-worktree spec layout).
            return Path(path).relative_to(anchor).as_posix()
        except ValueError:
            return path  # spec lives outside the mount project; keep absolute

    def release_spec_paths_from_mount(self, mount_project: Path | None = None) -> None:
        """Give up the spec ownership a mount being DISCARDED carried.

        The counterpart to :meth:`rebase_spec_paths_on`, and deliberately not its
        exact inverse — the two fields part company here because their roles do:

        * `dispatched_spec_file` / `dispatched_spec_snapshot` are the ATTEMPT's
          binding, the pair `recovery_flow` restores bytes through. The attempt died
          with its tree, so the binding has nothing left to name; clearing both
          together keeps the authority pair whole (a path without its snapshot is the
          one shape `_bind_dispatched_spec_for_attempt` never persists).
        * `spec_file` is the ACCEPTED artifact and outlives the attempt. The
          replacement mount will carry the same story's spec at the same
          mount-relative place, so the relative spelling is the one that re-resolves
          onto it — `verify.resolve_spec_path` probes a relative value against the
          live workspace and passes an absolute one through untouched.

        Leaving `spec_file` absolute into the deleted mount is what made the fresh
        attempt start UNBOUND: `_dispatched_spec_for_attempt` resolves it
        `strict=True`, the dead path raises, and the miss is silent because an
        unbound attempt is a legal state. `_record_dev_spec` cannot repair it either
        — it no-ops while `spec_file` is set.

        Uses the same relativization as `to_dict` — ``mount_project`` is the same
        anchor, defaulting to `worktree_path` — so the discarded-mount spelling and
        the persisted one cannot drift, which also means a spec OUTSIDE the mount
        project stays verbatim: it was never the mount's to give up. MUST be called
        while `worktree_path` still names the mount.
        """
        self.dispatched_spec_file = None
        self.dispatched_spec_snapshot = None
        self.dispatched_spec_absent = False
        self.spec_file = self._serialized_worktree_path(self.spec_file, mount_project)

    def release_mount_owned_state(self, mount_project: Path | None = None) -> None:
        """Give up EVERYTHING a mount owned: its spec ownership and the measurements
        taken inside it.

        One method because the two callers that stop using a mount — the restart
        discard and the isolation-flip arm — must give up the same set, and the second
        was written releasing only the spec half. That half-release is not a smaller
        version of the same thing, it is a different bug: `baseline_commit` and
        `baseline_untracked` are stamped from `self.workspace.root` (the unit under
        isolation), so leaving them set hands unit-mount operands to
        `recovery_flow.rollback_or_pause` running against the MAIN checkout. Neither
        fails loud there — linked worktrees share the object database, so the baseline
        still resolves and a reset onto it succeeds, while a fresh worktree is a
        tracked-only checkout whose empty untracked snapshot makes
        `verify._rollback_cleanup_plan` compute `untracked_files(repo) -
        baseline_untracked` as every untracked file in the operator's own checkout.
        Under an auto-recovering cause those are DELETED.

        Costs the re-run nothing: `_dev_phase` re-stamps both from whatever workspace
        it re-enters with, so clearing turns the `baseline_commit` leg into a correct
        no-op instead of a probe of the wrong tree.

        MUST be called while `worktree_path` still names the mount — the spec
        relativization is measured against it (or against ``mount_project``, the
        mount's project, when the caller knows it: see `release_spec_paths_from_mount`).
        """
        self.release_spec_paths_from_mount(mount_project)
        self.artifact_baseline = None
        self.artifact_destination = None
        self.artifact_source_digests = None
        self.artifact_tracked_source_oids = None
        self.artifact_acceptance_identity = None
        self.artifact_payload = None
        self.artifact_publication_complete = False
        self.integration_attempt = None
        # The candidate was composed for this mount's commit; `dispatch_base` is a
        # dispatch fact and survives.
        self.integration_candidate = None
        self.baseline_commit = None
        self.baseline_untracked = None
        self.baseline_artifacts = None

    def rebase_spec_paths_on(self, root: Path) -> None:
        """Re-absolutize both spec-ownership paths against the tree that owns them.

        The read-side inverse of :meth:`_serialized_worktree_path`, and the single
        implementation of that rule: `to_dict` persists a worktree-local spec
        RELATIVE to the mount and `from_dict` reads it back raw, so a consumer that
        resolves the raw value against anything else names the wrong tree. The main
        checkout carries the same `_bmad-output/...` layout, so that wrong tree
        answers `is_file()` and passes containment — the failure is silent, not an
        error.

        Both fields move together because they are one asymmetry: `spec_file` is the
        accepted/result artifact and `dispatched_spec_file` the attempt-owned input,
        and a caller re-anchoring one and not the other leaves a task naming two
        trees at once.

        Idempotent: an absolute value is already anchored (a spec outside the mount
        is persisted verbatim) and passes through untouched, so re-running this
        against the same root cannot double-join. `root` is the tree the values were
        persisted relative to — the MOUNT PROJECT, ``ProjectPaths.rebased(
        task.worktree_path).project`` (`task.worktree_path` itself unless the project
        is nested, DW-379) — never the caller's cwd or the main project.
        """
        self.spec_file = _rebased_on(self.spec_file, root)
        self.dispatched_spec_file = _rebased_on(self.dispatched_spec_file, root)

    def relativize_project_local_accepted_spec(self, project: Path) -> None:
        """Make a canonical project-local accepted spec portable to a worktree.

        Only the accepted ``spec_file`` is normalized. Prior-attempt dispatch path
        and snapshot fields remain byte-for-byte untouched until fresh attempt
        binding replaces them after the mount opens. Relative values already carry
        the intended authority, while external, missing, unresolvable, and
        symlink-external absolute values keep their original spelling. Resolving
        both sides before containment prevents a lexical in-project path through an
        outward symlink from being redirected into a replacement checkout.

        Every probe sits INSIDE the ``try``, the regular-file one included (DW-116).
        ``run_isolated`` calls this before its first ``except``, so an ``OSError`` out
        of ``target.is_file()`` — a TOCTOU against the ``strict=True`` resolve just
        above it, or a non-EACCES fault — killed the run rather than leaving the
        spelling alone. Non-raising behavior is byte-identical: a false probe still
        returns without relativizing, and so now does a raising one.
        """
        raw = self.spec_file
        if not raw or not Path(raw).is_absolute():
            return
        try:
            project_root = project.resolve(strict=True)
            target = Path(raw).resolve(strict=True)
            relative = target.relative_to(project_root)
            if not target.is_file():
                return
        except (OSError, RuntimeError, ValueError):
            return
        self.spec_file = relative.as_posix()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "StoryTask":
        dispatched_spec_snapshot = d.get("dispatched_spec_snapshot")
        if dispatched_spec_snapshot is not None:
            try:
                dispatched_spec_snapshot = base64.b64decode(
                    str(dispatched_spec_snapshot).encode("ascii"),
                    validate=True,
                )
            except ValueError as exc:
                raise ValueError(
                    f"story {d.get('story_key')!r}: dispatched_spec_snapshot " "is not valid base64"
                ) from exc
        return cls(
            story_key=d["story_key"],
            epic=int(d["epic"]),
            phase=Phase(d["phase"]),
            attempt=int(d.get("attempt", 0)),
            review_cycle=int(d.get("review_cycle", 0)),
            followup_reviews_spent=int(d.get("followup_reviews_spent", 0)),
            dev_usage_relaunches=int(d.get("dev_usage_relaunches", 0)),
            review_usage_relaunches=int(d.get("review_usage_relaunches", 0)),
            generation=int(d.get("generation", 0)),
            escalations_resolved_upto=int(d.get("escalations_resolved_upto", 0)),
            followup_review_recommended=bool(d.get("followup_review_recommended", False)),
            salvage_refile_pending=bool(d.get("salvage_refile_pending", False)),
            gate_started_at=float(d.get("gate_started_at", 0.0)),
            migration_recovery_format=int(d.get("migration_recovery_format", 0)),
            migration_ledger_doubt_owned=bool(d.get("migration_ledger_doubt_owned", False)),
            migration_commit_escalated=bool(d.get("migration_commit_escalated", False)),
            migration_ledger_rival=bool(d.get("migration_ledger_rival", False)),
            migration_rewrite_rejected=bool(d.get("migration_rewrite_rejected", False)),
            migration_uncharged_rewrite=(
                str(d["migration_uncharged_rewrite"])
                if d.get("migration_uncharged_rewrite") is not None
                else None
            ),
            migration_delivery_id=(
                str(d["migration_delivery_id"])
                if d.get("migration_delivery_id") is not None
                else None
            ),
            migration_delivery_pending=bool(d.get("migration_delivery_pending", False)),
            migration_delivery_counts=(
                {str(k): int(v) for k, v in d["migration_delivery_counts"].items()}
                if d.get("migration_delivery_counts") is not None
                else None
            ),
            reserved_repos=tuple(d.get("reserved_repos", ())),
            code_repos=d.get("code_repos", {}),
            pending_bystanders=d.get("pending_bystanders", {}),
            baseline_commit=d.get("baseline_commit"),
            baseline_untracked=(
                [str(p) for p in d["baseline_untracked"]]
                if d.get("baseline_untracked") is not None
                else None
            ),
            baseline_artifacts=_baseline_artifacts_from(d.get("baseline_artifacts")),
            baseline_ledger_digest=(
                str(d.get("baseline_ledger_digest"))
                if d.get("baseline_ledger_digest") is not None
                else None
            ),
            pre_harvest_ledger=(
                str(d.get("pre_harvest_ledger"))
                if d.get("pre_harvest_ledger") is not None
                else None
            ),
            pre_harvest_ledger_captured=bool(d.get("pre_harvest_ledger_captured", False)),
            post_engine_ledger_digest=(
                str(d.get("post_engine_ledger_digest"))
                if d.get("post_engine_ledger_digest") is not None
                else None
            ),
            harvest_wrote_ledger=bool(d.get("harvest_wrote_ledger", False)),
            ledger_changed_before_harvest=bool(d.get("ledger_changed_before_harvest", False)),
            bookkeeping_ledger=_bookkeeping_ledger_from(d.get("bookkeeping_ledger")),
            harvested_deferrals=[deepcopy(dict(item)) for item in d.get("harvested_deferrals", [])],
            bundle_closes_intended=[str(i) for i in d.get("bundle_closes_intended", [])],
            bundle_close_carry_date=str(d.get("bundle_close_carry_date", "") or ""),
            story_closes_intended=[str(i) for i in d.get("story_closes_intended", [])],
            ledger_seed_text=(
                str(d.get("ledger_seed_text")) if d.get("ledger_seed_text") is not None else None
            ),
            pinned_config_rewrites={
                str(rel): {str(k): str(v) for k, v in dict(entry).items()}
                for rel, entry in dict(d.get("pinned_config_rewrites") or {}).items()
            },
            board_advance_intended=(
                str(d["board_advance_intended"])
                if d.get("board_advance_intended") is not None
                else None
            ),
            accepted_dev_session_index=(
                int(d["accepted_dev_session_index"])
                if d.get("accepted_dev_session_index") is not None
                else None
            ),
            rejected_dev_task_id=str(d.get("rejected_dev_task_id", "") or ""),
            harvest_carry_commit_pending=bool(d.get("harvest_carry_commit_pending", False)),
            isolated_ledger_carried=bool(d.get("isolated_ledger_carried", False)),
            artifact_baseline=deepcopy(d.get("artifact_baseline")),
            artifact_destination=d.get("artifact_destination"),
            artifact_source_digests=deepcopy(d.get("artifact_source_digests")),
            artifact_tracked_source_oids=deepcopy(d.get("artifact_tracked_source_oids")),
            artifact_acceptance_identity=(
                str(d["artifact_acceptance_identity"])
                if d.get("artifact_acceptance_identity") is not None
                else None
            ),
            artifact_payload=deepcopy(d.get("artifact_payload")),
            artifact_publication_complete=bool(d.get("artifact_publication_complete", False)),
            integration_attempt=deepcopy(d.get("integration_attempt")),
            dispatch_base=(str(d["dispatch_base"]) if d.get("dispatch_base") else None),
            integration_candidate=deepcopy(d.get("integration_candidate")),
            spec_file=d.get("spec_file"),
            dispatched_spec_file=d.get("dispatched_spec_file"),
            dispatched_spec_snapshot=dispatched_spec_snapshot,
            commit_sha=d.get("commit_sha"),
            operator_actions=[str(a) for a in d.get("operator_actions", [])],
            defer_reason=d.get("defer_reason"),
            env_fault_site=d.get("env_fault_site"),
            preserve_ref=d.get("preserve_ref"),
            preserve_partial=bool(d.get("preserve_partial", False)),
            preserve_from_attempt=bool(d.get("preserve_from_attempt", False)),
            rearmed=bool(d.get("rearmed", False)),
            resolved_redrive=bool(d.get("resolved_redrive", False)),
            dispatched_spec_absent=bool(d.get("dispatched_spec_absent", False)),
            plan_checkpoint_pending=bool(d.get("plan_checkpoint_pending", False)),
            plan_review_owed=bool(d.get("plan_review_owed", False)),
            sentinel_kind=str(d.get("sentinel_kind", "")),
            restore_patch=d.get("restore_patch"),
            adopt_pending=bool(d.get("adopt_pending", False)),
            reverify_from=str(d.get("reverify_from", "") or ""),
            reverify_replayed=str(d.get("reverify_replayed", "") or ""),
            dw_ids=[str(i) for i in d.get("dw_ids", [])],
            bundle_file=d.get("bundle_file"),
            worktree_path=str(d.get("worktree_path", "")),
            worktree_identity=_identity_record_from(d.get("worktree_identity")),
            branch=str(d.get("branch", "")),
            sessions=[SessionRecord.from_dict(s) for s in d.get("sessions", [])],
            tokens=TokenUsage.from_dict(d.get("tokens", {})),
            token_budget_warned=bool(d.get("token_budget_warned", False)),
            ticket=_ticket_binding_from(d.get("ticket")),
            ticket_done_pending=bool(d.get("ticket_done_pending", False)),
            ticket_park_pending=str(d.get("ticket_park_pending", "") or ""),
            ticket_commit_pending=bool(d.get("ticket_commit_pending", False)),
            ticket_premark_status=str(d.get("ticket_premark_status", "") or ""),
            ticket_premark_digest=str(d.get("ticket_premark_digest", "") or ""),
            worked_s=_optional_seconds(d.get("worked_s")),
            restart_worked_s=_optional_seconds(d.get("restart_worked_s")),
            worked_since=_optional_seconds(d.get("worked_since")),
            dispatch_seq=_optional_dispatch_seq(d.get("dispatch_seq")),
            recut_count=_optional_dispatch_seq(d.get("recut_count")),
            recut_refs=_str_list_from(d.get("recut_refs")),
        )


def _optional_dict(raw: object) -> dict[str, Any] | None:
    """Rehydrate a present-only JSON object: a dict reads back as a copy,
    anything else (absent, malformed) as None."""
    if not isinstance(raw, dict):
        return None
    return dict(cast("dict[str, Any]", raw))


def _str_list_from(raw: object) -> list[str]:
    """Rehydrate a present-only list of strings: a list reads back with its
    string items, anything else (absent, malformed) as empty."""
    if not isinstance(raw, list):
        return []
    return [item for item in cast("list[object]", raw) if isinstance(item, str)]


def _optional_dispatch_seq(raw: object) -> int | None:
    """Rehydrate a present-only `StoryTask.dispatch_seq` (or `recut_count`): only
    a positive int (never a bool) is a sequence number (or a count); anything
    else reads as never dispatched (never re-cut)."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _integration_cursor_from(raw: object) -> int:
    """Rehydrate `RunState.integration_cursor`: a non-negative int (never a
    bool), else 0 — it is observability, never routing."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


def _workers_from(raw: object) -> dict[str, dict[str, Any]]:
    """Rehydrate `RunState.workers`: a mapping of story key to record mapping;
    anything else (legacy state, a malformed entry) reads back empty / dropped."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, record in cast(dict[object, object], raw).items():
        if isinstance(record, dict):
            out[str(key)] = {str(k): v for k, v in cast(dict[object, Any], record).items()}
    return out


def _draining_from(raw: object) -> dict[str, Any] | None:
    """Rehydrate `RunState.draining`: a mapping, else None (legacy or malformed)."""
    if not isinstance(raw, dict):
        return None
    return {str(k): v for k, v in cast(dict[object, Any], raw).items()}


def _optional_str(raw: object) -> str | None:
    """Rehydrate a present-only `RunState` worker pin string: absent or empty
    is None (an ordinary run); anything else is its text."""
    if raw is None or raw == "":
        return None
    return str(raw)


def _optional_int(raw: object, what: str = "worker slot") -> int | None:
    """Rehydrate a present-only optional `RunState` int (a worker slot, the owed
    retro epic): absent is None. A present value that is not an int fails loud,
    like every other persisted numeric field; ``what`` names it in the error."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{what} field is not an int: {raw!r}")
    return raw


def _optional_seconds(raw: object) -> float | None:
    """Rehydrate a present-only `StoryTask` worked-time float: absent (None)
    stays None, meaning untracked. A present value that is not a number fails
    loud, like every other persisted numeric field."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ValueError(f"worked-time field is not a number: {raw!r}")
    return float(raw)


def format_clock(seconds: float) -> str:
    """A duration in whole seconds as `M:SS` below an hour (`1:35`, `52:22`)
    and `H:MM:SS` from an hour up (`12:04:05`). The one clock format the
    surfaces share: the TUI's parked-prompt countdown and `time` column, and
    the worked time `bmad-loop status` prints. A negative value (a clock
    stepped backward) reads as `0:00`; callers clamp a past deadline first."""
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def worked_cell(total: float | None, since_restart: float | None) -> str:
    """A task's worked time for display: `-` when it was never tracked (a run
    recorded before worked time existed), one clock when the time since the
    last restart matches the total within a second, else the total followed by
    the time since the restart in parentheses (`12:04:05 (12:03)`)."""
    if total is None:
        return "-"
    if since_restart is None or abs(total - since_restart) < 1.0:
        return format_clock(total)
    return f"{format_clock(total)} ({format_clock(since_restart)})"


# Sites whose fault fired AFTER a session's own verdict: the decision seam re-probed a
# failure the deciders were about to charge, or a session's claim was confirmed —
# both reached for crashed and timed-out sessions too (a third-party adapter's
# non-completed result can carry a claim). Only a COMPLETED session left a product
# worth re-verifying there; a crashed or timed-out one did not, so its escalation
# needs a plain re-arm (a dev re-drive), not a replay over an earlier record. All map
# to the `dev` record role: `Engine._fix_phase` dispatches its repair sessions under
# the dev adapter, so a fix session is recorded as `role="dev"` like the attempt it
# repairs.
_REVERIFY_DECISION_SITE_ROLES = {
    "probe:decision:dev": "dev",
    "probe:decision:fix": "dev",
    "probe:claim:dev": "dev",
    "probe:claim:fix": "dev",
}


def env_fault_site_reverifiable(task: StoryTask) -> bool:
    """Whether an ESCALATED task's recorded environment fault leaves a product that
    `resolve --reverify` can replay verify against (DW-522).

    True for every site in `ENV_FAULT_SITES` except the dispatch sites
    (`probe:dispatch:*`): those fired before a session ran, so there is nothing to
    re-verify. `probe:decision:dev` / `probe:decision:fix` and `probe:claim:dev` /
    `probe:claim:fix` additionally require the role's LATEST session record (plugin
    workflow sessions excluded) to be `completed` — the seam re-probes crashed and timed-out sessions too, and those
    produced no verifiable attempt. False for no
    site, and for any value outside the closed vocabulary (fail closed)."""
    site = task.env_fault_site
    if site is None or site not in ENV_FAULT_SITES:
        return False
    if site.startswith(ENV_FAULT_SITE_DISPATCH_PREFIX):
        return False
    role = _REVERIFY_DECISION_SITE_ROLES.get(site)
    if role is None:
        return True
    latest = next((s for s in reversed(task.sessions) if s.role == role and not s.label), None)
    return latest is not None and latest.status == "completed"


@dataclass(frozen=True)
class PauseSnapshot:
    """The eight fields :meth:`RunState.clear_pause` clears, captured just before a
    resume clears them so a resume that fails before its engine starts can put
    them back (:meth:`RunState.restore_pause`). Without it that failure left an
    escalated story behind a run with no pause stage, which ``resolve`` refused."""

    paused_reason: str | None
    paused_stage: str | None
    paused_story_key: str | None
    paused_reset_at: str | None
    paused_limit_class: str | None
    stopped: bool
    crashed: bool
    crash_error: str | None


@dataclass
class RunState:
    run_id: str
    project: str
    started_at: str
    # The git root this run's code work happens in — `paths.repo_root`, which is
    # `paths.project` unless `_bmad/bmm/config.yaml` sets a `repo_root:` override.
    # Persisted because `runs.rearm_escalation` runs OUT OF PROCESS from the engine
    # and had only `project` to reach for, so it advanced the attempt baseline by
    # reading HEAD of a repo the proof-of-work gate never measures. Empty means a
    # state.json written before this field existed; `code_root` then falls back to
    # `project`, which is exactly the pre-upgrade behavior and the correct answer
    # for every run without the override.
    repo_root: str = ""
    # Intent marker for `runs.restamp_code_root`: True from the atomic state write
    # that moved `repo_root` until the `rearm-code-root-restamped` journal record
    # for that move has landed. state.json and the journal are two files with no
    # transaction across them, so the move and its record cannot be made durable
    # in one step; this flag rides the state write itself, which is what lets a
    # retry tell "moved and recorded" from "moved, record still owed" — the one
    # distinction that keeps the record retryable without ever asserting a move
    # that was not persisted. Consumed by whichever surface retries first, and by
    # both the same way: a second `restamp_code_root` and a plain `resume` each
    # discharge the debt with their own `rearm-code-root-restamped` append naming
    # the root THIS field's `repo_root` still describes, before overwriting it —
    # never by folding it into another line, which would answer an A→B debt with a
    # row that names no root. Deliberately absent from `documents.py`'s `--json`
    # projection (schema 1), like `rearmed` / `resolved_redrive`.
    code_root_restamp_pending: bool = False
    # One-resume latch for `bmad-loop resume --accept-baseline` (DW-371). Written
    # True or False by `cli._prepare_resume_locked` on EVERY resume, so a plain,
    # TUI, or `resolve` re-arm resume clears a stale latch; the engine also clears
    # it once in-flight recovery returns normally. While set, the restart arms
    # re-stamp each restarted in-place task's baseline from the current checkout
    # BEFORE the rollback, so commits made while the run was down become the new
    # baseline instead of being parked and reset over. Deliberately absent from
    # `documents.py`'s `--json` projection (schema 1).
    accept_baseline: bool = False
    # The run dir's mint-time identity, ``(st_dev, st_ino)`` (DW-446): recorded by
    # `runsetup.compose_run`/`compose_sweep` from the claim that minted the dir.
    # `Journal.write_verify_stream` compares the run dir it opens against it, so
    # `runs/` or `runs/<id>/` swapped for a link to a tree holding a real `<id>/`
    # refuses. None — a pre-upgrade state.json, an unpinnable or zero-inode claim
    # — refuses the verify stream (on the win32 arm too, which before DW-446 wrote
    # through a zero-inode run dir) until `runs.reconcile_root_identities`
    # backfills it on resume/re-arm; a zero-inode run dir never backfills. A
    # non-None record is never overwritten except the locked `st_dev` re-bind
    # (same `st_ino`, still a real directory). Deliberately absent from
    # `documents.py`'s `--json` projection (schema 1).
    run_dir_identity: tuple[int, int] | None = None
    policy_snapshot: dict[str, Any] = field(default_factory=dict)
    # SECONDARY copy of the host-exec baseline (#498) — runsetup.config_digest over
    # the agent-writable config that reaches HOST code execution: verify commands,
    # the resolved launch binary/args/env, the plugin allowlist (#461 point 4).
    #
    # The one resume TRUSTS is out of the tree (`runs.write_trusted_config_digest`),
    # because a baseline whose whole job is to police the agent-writable tree cannot
    # live in it — a session that rewrote policy.toml could blank this field in the
    # same breath and silence the warning `resume` owes the operator. So this copy is
    # never preferred: `_resume_paused_run` consults it ONLY when the state root
    # holds no file for the run, which is what keeps rewriting it pointless (the
    # #498 attack test asserts exactly that).
    #
    # It is still written, and must be, for the two cases where the out-of-tree file
    # is honestly absent rather than tampered away — in both, this copy is the run's
    # only surviving pin:
    #   * the state root is keyed by the project's RESOLVED PATH (`runs.project_tag`),
    #     so moving or renaming the project keys the run somewhere new and orphans
    #     its state subtree (docs/reference/run-state.md documents the GC half of this). state.json
    #     lives in the run dir and travels with it. Same for a BMAD_LOOP_STATE_DIR
    #     that changes between launch and resume.
    #   * a run PAUSED before #498 has its baseline here and nowhere else; the first
    #     resume under this code reads it and mints the out-of-tree file.
    # Dropping it would turn "this run has a pin" into "this run has none" in all of
    # them. Empty means what it always did — no prior pin, hence no warning — which
    # is why the resume compare is guarded on non-emptiness. The auto-sweep gate has
    # never read this field: it compares against its own in-memory closure baseline,
    # which no session can reach.
    trusted_config_digest: str = ""
    current_epic: int | None = None
    # epic-number runs under worktree isolation only: the epic whose auto-retro
    # commit this run started and has not yet landed. Latched (and saved) BEFORE
    # `_settle_retro_tree` waits on the integration lock, cleared once the commit
    # lands or no retro doc is left dirty. A resume re-settles an `already-done`
    # retro only for the epic named here (`_resettle_owed_retro`), so a retro doc
    # or board edited during a pause is never committed as this run's retro. A
    # pre-latch `state.json` loads None: nothing is owed.
    retro_commit_owed: int | None = None
    # the run's story scope + cap, as passed on the launching CLI (`--epic`,
    # `--story`, `--max-stories`). Persisted so `resume` rebuilds the Engine with
    # the SAME selector — otherwise a resumed `--epic N` run silently widens to
    # every epic and can jump out of its scope at the next pick. A tickets run
    # stores its resolved `--story` ticket ref here and its `--epic` slug in
    # `ticket_epic_filter` (`epic_filter` stays None).
    epic_filter: int | None = None
    story_filter: str | None = None
    max_stories: int | None = None
    paused_reason: str | None = None
    paused_stage: str | None = None
    paused_story_key: str | None = None
    # A usage-limit pause's structured facts (DW-591), recorded with the pause by
    # :meth:`record_pause` so `resolve --at-reset` never parses the reason prose.
    # `paused_reset_at`: the limit's reset as ISO-8601, only when it resolved
    # (an unresolved clause keeps its raw text in `paused_reason` alone).
    # `paused_limit_class`: the list the live sighting matched
    # (`SessionResult.usage_limit_class`, "blocked" | "wait"). Both None on every
    # other pause and on state written before they existed.
    paused_reset_at: str | None = None
    paused_limit_class: str | None = None
    finished: bool = False
    # deliberately stopped (bmad-loop stop / engine SIGTERM); distinct from a
    # crash. Resume clears it via clear_pause(), so a stopped run is resumable.
    stopped: bool = False
    # an unexpected exception escaped Engine.run() and was recorded (crash.txt +
    # run-crash journal). Distinct from `stopped`; resume clears it via
    # clear_pause() so a crashed run re-arms like a stopped one. crash_error is a
    # short "Type: message" for display; the full traceback lives in crash.txt.
    crashed: bool = False
    crash_error: str | None = None
    run_type: str = "story"  # "story" | "sweep" — resume/status dispatch on it
    # DW-525: the id of the FINISHED run this run is a standalone kept-unit replay
    # of (`resolve <finished-run> --reverify --story <key>`, `unitreplay`), or ""
    # for every ordinary run. Pinned at mint like `run_type` — resume never
    # re-derives it. While set, `Engine._loop` processes only the seeded unit: it
    # returns right after in-flight recovery, so a replay never picks new stories,
    # runs the run-end retrospective or auto-sweeps. Deliberately absent from
    # `documents.py`'s `--json` projection (schema 1).
    replay_of: str = ""
    # Parallel fan-out only: a WORKER run's pins (`workerrun`). `worker_of` is the
    # id of the coordinator run that spawned this worker, or None for every
    # ordinary run. Pinned at mint like `replay_of` — resume never re-derives it.
    # While set, `Engine._loop` drives only the seeded unit (`story_filter`) to
    # BUILT and ends; it never integrates, picks or does run-level work.
    # `worker_slot`/`worker_slots` are the 1-based slot and slot count ingested
    # from the worker process env (`envvars.worker_slot_env`), exported to every
    # session the worker starts. `worker_base` is the full dispatch-base sha the
    # coordinator pinned: the unit's worktree opens on it, never on the target
    # ref. `documents.py`'s `--json` projection (schema 1) carries `worker_of`
    # and `worker_slot`; `worker_slots` and `worker_base` are deliberately absent.
    worker_of: str | None = None
    worker_slot: int | None = None
    worker_slots: int | None = None
    worker_base: str | None = None
    # A worker run of a RE-CUT unit only: the spend of the unit's earlier attempts
    # (`StoryTask.spend_carry`, from the coordinator's re-cut placeholder via
    # `workerrun.WorkerSeed`), applied to the unit's task when the worker
    # registers it (`StoryTask.apply_spend_carry`), so its token budget and worked
    # time count every attempt and its session ids mint under a generation past
    # every carried session's. None for every other run; written present-only so
    # legacy-shaped state round-trips byte-stable.
    worker_carry: dict[str, Any] | None = None
    # A worker run in a workspace only: the code repositories its coordinator reserved
    # for the unit (`workerrun.WorkerSeed.repos`). The worker resolves its targets from
    # the live metadata and refuses to mount any other set. Present-only as above.
    worker_repos: tuple[str, ...] = ()
    # A NESTED auto-sweep's pin: the id of the run whose engine composed this
    # sweep in its own process (`runsetup.compose_sweep`, from
    # `runs.owner_run_dir()`), or None for a top-level `bmad-loop sweep`, a worker
    # run and every story run. Pinned at compose like `worker_of` — resume never
    # re-derives it. `runs.nested_sweep_runs` scans sweep runs for it, so `stop`
    # of the owner reaches this sweep's worker runs and the owner's engine waits
    # for them; the owner's own `state.json` never records the link (its engine
    # stays that file's single writer). Deliberately absent from `documents.py`'s
    # `--json` projection (schema 1).
    owner_run: str | None = None
    # Version of the separately persisted sweep.json options format. Zero means
    # a pre-marker run, where a missing options file is the legacy unrestricted
    # shape. Selector-capable sweeps stamp the current nonzero version at launch,
    # so losing sweep.json cannot silently widen them on resume.
    sweep_options_version: int = 0
    # SHA-256 of the exact sweep.json bytes published for the current format.
    # State and options are separate atomic files; this binding makes replacing
    # a targeted run's valid options with an unrestricted document fail closed.
    sweep_options_digest: str = ""
    # story-queue source (policy.StoriesPolicy.source), pinned at run start so
    # resume/resolve rebuild the right engine (StoriesEngine vs the sprint Engine)
    # without re-reading policy — a policy edit mid-run must not switch a live run's
    # mode. `run_type` stays "story" for both; `source` selects the picker.
    source: str = "sprint-status"
    # stories mode only: the project-relative (or absolute) spec folder holding
    # stories.yaml + SPEC.md. Empty under sprint-status.
    spec_folder: str = ""
    # BMAD v7 only: the `[core] active_initiative` the run picked from, and its
    # canonical folder, pinned at run start (bmadconfig.ProjectPaths). The live
    # value can change under a paused run; tickets mode compares the two so a
    # resume never builds another initiative's ticket, and a v7 sweep's resume
    # refuses a change (`runsetup.sweep_initiative_conflict`) so it never sweeps
    # another initiative's ledger. Empty on v6 runs and on state written before
    # the pin existed.
    initiative: str = ""
    initiative_folder: str = ""
    # BMAD v7 tickets runs only: the parent initiative whose child this run
    # builds (`initiative`/`initiative_folder` then name the child, a sibling
    # folder of the parent's), or None for a run that builds the active
    # initiative itself — every run today, and every state.json written before
    # the field existed.
    parent_initiative: str | None = None
    # tickets mode only. `ticket_epic_filter`: the `--epic` selector as an epic
    # slug ("" = every epic). `ticket_story_approvals`: refs whose refined
    # `plan_checkpoint` story file an operator approved this run, so the pick
    # dispatches them instead of pausing again. `ticket_epic_closures`: epic slug ->
    # the closure disposition this run recorded at its epic boundary (a retro
    # verdict, e.g. "rejected", holds every later epic until the epic is closed;
    # "unknown" when no verdict was read). `ticket_epic_closure_resumed`: epic slugs
    # whose closure pause a resume answered (recorded by the resume prologue), so a
    # closure recorded without its pause reaching the operator pauses again.
    # `ticket_epic_closure_acked`: epic slugs whose non-rejected closure pause an
    # operator resumed past, so it pauses once.
    ticket_epic_filter: str = ""
    ticket_story_approvals: list[str] = field(default_factory=list)
    ticket_epic_closures: dict[str, str] = field(default_factory=dict)
    ticket_epic_closure_resumed: list[str] = field(default_factory=list)
    ticket_epic_closure_acked: list[str] = field(default_factory=list)
    # tickets mode and v7 sweeps: the ticket-store topology classified at run start
    # (`ticketstore.StoreTopology.to_dict`: layout, placement, versioning,
    # store_root, store_repo). Resume re-classifies the store and refuses on any
    # difference; a shared store sets `ProjectPaths.shared_store` for the engine.
    # Empty on other runs and on state written before it existed.
    store_topology: dict[str, str | None] = field(default_factory=dict)
    # sweep runs only: the triage->bundles cycle in progress; 1 maps to the
    # legacy (unsuffixed) artifact names so old paused runs resume unchanged
    sweep_cycle: int = 1
    # sweep runs only: the run's own dispositions of deferred-work decisions —
    # ids already journaled as skipped-unattended, and ids whose recorded answer
    # this run already journaled as DROPPED (and notified). Persisted so a
    # pause/resume of the SAME run does not re-announce a disposition it already
    # made; deliberately run-scoped, so a NEW run re-evaluates every decision
    # from scratch. Deliberately NOT the human's answer either: that stays in
    # `<run>/decisions.json`, auditable and untouched — only the disposition the
    # run reached about it lives here.
    sweep_skipped_decisions: list[str] = field(default_factory=list)
    sweep_dropped_decisions: list[str] = field(default_factory=list)
    # sweep runs only, and a VERDICT rather than a disposition (DW-200): ids whose
    # `build` answer this run recorded while `record_decision` reported writing no
    # `decision:` line. It answers a different question from the two lists above —
    # "this answer's ledger line never landed", not "this disposition was already
    # announced" — and neither replaces the other. Persisted because the verdict is
    # observed in `_decisions_phase` and consumed in `_materialize_bundles`: an
    # interruption anywhere between them must not resume into a materialized bundle
    # for an id the ledger holds no entry for. Cleared by the drop that announces
    # it, in the same `_save()` that quarantines the id in
    # `sweep_dropped_decisions`. An id no later drop announces remains until the
    # run ends; this list never doubles as a second announcement gate.
    sweep_unlanded_decisions: list[str] = field(default_factory=list)
    # sweep runs only, and the RUN's ledger-publication doubt rather than a
    # cycle's (DW-218/219). `_ledger_in_doubt` / `_close_ledger_in_doubt` live on
    # the SweepEngine instance and are cycle-scoped by design; this mirrors them
    # the moment either is armed, because the window that loses them is between
    # the arming site and `_cycle`'s dispatch gate reporting: a stop request
    # observed in the withheld branch, or any crash in the same span, ends the
    # process with the verdict held only in memory, and the resume then dispatches
    # the bundles whose `git add -A` sweeps the half-written ledger into HEAD.
    # It follows the latch it mirrors rather than outliving it: a later effect
    # landing in the same decision walk proves the ledger reads and writes again,
    # and `_release_ledger_doubt` clears the mirror there — but ONLY for an arm
    # THIS process made. The mirror is left standing while the close phase's latch
    # is armed this cycle, and whenever it was inherited from a previous process,
    # because "the ledger reads and writes again" is a statement about this
    # process's LAST ATTEMPT and nothing wider — not about a write a different
    # phase made, nor about bytes a previous process left on disk. Those two wait
    # for the documented repair: a human edits the ledger
    # and re-runs `bmad-loop sweep`, which is a NEW run with fresh state, so the
    # residual stickiness cannot contaminate a later cycle: `_loop` stops or
    # returns when doubt remains armed at the boundary. A cycle that releases its
    # doubt can continue repeating with a clear mirror. Absent from an
    # older `state.json`, it reads False: a compatibility default, so that run
    # resumes exactly as it does today. Not evidence the run which wrote it was
    # healthy — it could have armed an instance latch and lost it at the same
    # interruption this field closes.
    sweep_ledger_in_doubt: bool = False
    # sweep runs only: a ledger write this run published whose commit has not yet
    # landed. Latched BEFORE the already-resolved close and each decision effect
    # write, cleared by the ledger-family `_commit_ledger` once git says the file
    # is at HEAD, and settled at the top of a resume. The two sites gate their own
    # commit on THIS invocation's write result (DW-183/DW-185), and a process that
    # dies between the publish and the commit replays as an invocation that wrote
    # nothing — so without the debt on disk the closure the journal already claims
    # stays dirty ahead of the cycle's bundles. A pre-latch `state.json` loads
    # False and resumes exactly as before.
    sweep_ledger_commit_owed: bool = False
    # coordinated v7 sweeps only: a ledger store commit (T3/T4) a bundle's close
    # or defer owed while workers were in flight. Its whole-file commit waits for
    # the cycle's zero-in-flight barrier, so it never captures another in-flight
    # bundle's early close; a resume publishes it before cycle 1. A pre-latch
    # `state.json` loads False.
    sweep_ledger_store_publish_owed: bool = False
    # auto-sweep triggers already fired this run (e.g. "epic-1", "run-end");
    # guards re-fire on resume
    sweeps_triggered: list[str] = field(default_factory=list)
    # auto-sweep triggers this run did NOT deliver, trigger -> SWEEP_REFUSED_*.
    # Kept apart from sweeps_triggered rather than folded into it: that list is
    # the re-fire latch, and widening it to a mapping would silently degrade the
    # per-element sanitizer loop in diagnostics.py. A trigger may appear in both
    # (SWEEP_REFUSED_FAILED = a child that started and then failed).
    sweeps_refused: dict[str, str] = field(default_factory=dict)
    # worktree-isolation mode only: the branch every unit merges back into,
    # resolved once at run start (default = the branch checked out then) and
    # pinned so resume keeps targeting the same branch.
    target_branch: str = ""
    # free-form scratch space shared across plugin hooks (HookContext.shared).
    # Persisted so a plugin's cross-stage state survives pause/resume; values
    # MUST be JSON-serializable. Empty + untouched on a zero-plugin run.
    plugin_shared: dict[str, Any] = field(default_factory=dict)
    # Worktree isolation only: the integration lane. `integration_queue` holds the
    # story keys of dispatched isolated units the lane has not retired yet, in
    # ascending `StoryTask.dispatch_seq`. Only the head integrates: a head that is
    # BUILT is merged onto the target, a head that is terminal (or names no task)
    # is retired, and any other head blocks everything behind it (head-of-line),
    # so units land in dispatch order whatever order they finish building in.
    # `integration_cursor` is the highest `dispatch_seq` retired so far: the
    # order proof, observability only. Both always written; legacy state reads
    # back empty / 0.
    integration_queue: list[str] = field(default_factory=list)
    integration_cursor: int = 0
    # Parallel fan-out only: a COORDINATOR run's worker runs, keyed by story key
    # (`coordinator.WorkerRecord.to_dict` shapes: run_id, slot, pid, dispatch_seq,
    # dispatch_base, state, detail). Empty on every other run; legacy state
    # reads back empty.
    workers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Parallel fan-out only: the coordinator's drain in progress
    # (`coordinator.Drain.to_dict`: reason, trigger_unit, pause_reason,
    # reset_at, limit_class, and lane — the lane pause's stage, reason,
    # story_key, reset_at, limit_class, or None), None when not draining. Persisted so a crashed
    # coordinator does not forget it; cleared by the next resume.
    draining: dict[str, Any] | None = None
    # Parallel re-cut only: `recut_pending` holds the story keys the coordinator
    # re-cut (`StoryTask.recut_placeholder`) and has not re-dispatched yet, in
    # re-cut order. `overlap_latched` holds the scopes (a ticket epic, or the
    # whole sweep) latched to serial after a re-cut in them, sorted and unique
    # (`[parallel] serialize_after_overlap`). Both always written; legacy state
    # reads back empty.
    recut_pending: list[str] = field(default_factory=list)
    overlap_latched: list[str] = field(default_factory=list)
    tasks: dict[str, StoryTask] = field(default_factory=dict)

    @property
    def paused(self) -> bool:
        return self.paused_reason is not None

    @property
    def code_root(self) -> Path:
        """The tree git runs against for this run — ``repo_root`` when the run
        recorded one, else ``project``.

        The single reader of the pair, so an out-of-process consumer
        (``runs.rearm_escalation``) cannot pick the wrong one, and a pre-upgrade
        state.json (empty ``repo_root``) degrades to precisely what it did before
        rather than to a path that does not exist."""
        return Path(self.repo_root or self.project)

    @property
    def bmad_root(self) -> Path:
        """The BMAD project of this run's main checkout: where its specs, stories and
        ticket tree are. ``project``, except in a workspace run: that one is launched
        from the parent folder, and its code root is always the BMAD repository
        (``bmadconfig.load_paths`` refuses any other layout)."""
        workspace: object = self.policy_snapshot.get("workspace")
        if isinstance(workspace, dict) and cast("dict[str, object]", workspace).get("enabled"):
            return self.code_root
        return Path(self.project)

    def mount_project(self, task: StoryTask) -> Path | None:
        """The mount project of ``task``'s recorded mount, or None without one.

        ``ProjectPaths.rebased(<mount>).project`` recomputed from what this state
        records — ``project`` and :attr:`code_root` — through the one shared
        definition, :func:`mountpaths.rebased_project`: the mount itself unless the
        project is nested inside the code root (DW-379). The anchor every relative
        spec spelling of that task is persisted against and read back from.

        A recorded pair that looks DISJOINT answers the mount itself, the pre-DW-379
        anchor. No mount is ever made for a disjoint layout (worktree isolation refuses
        it), so a recorded mount beside such a pair means the recorded spellings went
        stale — a project moved in the default config keeps its launch-time `project`
        while resume re-stamps `repo_root` — and the default config's answer is the
        mount root."""
        if not task.worktree_path:
            return None
        mount = Path(task.worktree_path)
        if project_offset(Path(self.project), self.code_root) is None:
            return mount
        return rebased_project(Path(self.project), self.code_root, mount)

    def handled_keys(self) -> set[str]:
        """Story keys this run already drove to a terminal phase."""
        return {k for k, t in self.tasks.items() if t.terminal}

    def record_pause(
        self,
        reason: str,
        stage: str,
        story_key: str | None,
        *,
        reset_at: str | None = None,
        limit_class: str | None = None,
    ) -> None:
        """Record a pause. The usage-limit facts are written on every pause, so a
        pause that is not a usage limit stores None rather than inheriting a
        previous pause's values."""
        self.paused_reason = reason
        self.paused_stage = stage
        self.paused_story_key = story_key
        self.paused_reset_at = reset_at
        self.paused_limit_class = limit_class

    def clear_pause(self) -> None:
        self.paused_reason = None
        self.paused_stage = None
        self.paused_story_key = None
        self.paused_reset_at = None
        self.paused_limit_class = None
        self.stopped = False
        self.crashed = False
        self.crash_error = None

    def pause_snapshot(self) -> PauseSnapshot:
        """Exactly the fields :meth:`clear_pause` clears, for :meth:`restore_pause`."""
        return PauseSnapshot(
            paused_reason=self.paused_reason,
            paused_stage=self.paused_stage,
            paused_story_key=self.paused_story_key,
            paused_reset_at=self.paused_reset_at,
            paused_limit_class=self.paused_limit_class,
            stopped=self.stopped,
            crashed=self.crashed,
            crash_error=self.crash_error,
        )

    def restore_pause(self, snapshot: PauseSnapshot) -> None:
        """Undo a :meth:`clear_pause` from the :meth:`pause_snapshot` taken before it."""
        self.paused_reason = snapshot.paused_reason
        self.paused_stage = snapshot.paused_stage
        self.paused_story_key = snapshot.paused_story_key
        self.paused_reset_at = snapshot.paused_reset_at
        self.paused_limit_class = snapshot.paused_limit_class
        self.stopped = snapshot.stopped
        self.crashed = snapshot.crashed
        self.crash_error = snapshot.crash_error

    def in_flight_keys(self) -> list[str]:
        """The story keys of this coordinator's worker runs still building: every
        `workers` record whose ``state`` is ``running``, in record
        ``dispatch_seq`` order (a missing or non-int seq sorts last), then key.
        The one definition of "in flight"."""
        running: list[tuple[int, int, str]] = []
        for key, record in self.workers.items():
            if record.get("state") != "running":
                continue
            seq: object = record.get("dispatch_seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                running.append((0, seq, key))
            else:
                running.append((1, 0, key))
        return [key for _, _, key in sorted(running)]

    def cache_read_weight(self) -> float:
        """The run's cache-read weight from its persisted policy snapshot; the
        product default (policy.LimitsPolicy.cache_read_weight = 0.1) when the
        snapshot predates the field or is malformed. Lets the TUI show the same
        weighted total the engine's budget uses without importing Policy.

        The snapshot is re-stamped at every engine start (run, sweep, resume), so
        on a resumed run this is the *resuming* process's weight, matching what
        that process enforces. Edit the weight and resume and the run's whole
        accumulated history re-weights — totals are recomputed from raw counts,
        and the budget has always judged cumulative counts at the live weight."""
        limits = self.policy_snapshot.get("limits")
        if isinstance(limits, dict):
            try:
                return float(limits["cache_read_weight"])
            except (KeyError, TypeError, ValueError):
                pass
        return 0.1

    def max_parallel_snapshot(self) -> int:
        """The run's ``[scm] max_parallel`` from its persisted policy snapshot; 1
        (serial) when the snapshot predates the field or holds anything but an
        int >= 1. The snapshot is the value the engine enforces (re-stamped at
        every engine start, as for :meth:`cache_read_weight`), so read-model
        surfaces project it without importing Policy."""
        scm: object = self.policy_snapshot.get("scm")
        if isinstance(scm, dict):
            value: object = cast("dict[str, object]", scm).get("max_parallel")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                return value
        return 1

    def is_coordinator(self) -> bool:
        """True for a run coordinating worker runs: one of its worker runs is
        still running (:meth:`in_flight_keys`), or its snapshot allows
        ``max_parallel`` above 1 and it holds a worker record. Its in-flight
        work is then its running worker runs, not a "current item"; operator
        surfaces pick their graceful-stop wording by it. Judged from the
        records, not from the snapshot alone: a run that only *could* fan out
        (a replay, a sweep that may not coordinate, a coordinator settled back
        to ``max_parallel`` 1) builds one item at a time, and a worker run
        holds no worker records."""
        return bool(self.in_flight_keys()) or (
            self.max_parallel_snapshot() > 1 and bool(self.workers)
        )

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "run_id": self.run_id,
            "project": self.project,
            "repo_root": self.repo_root,
            "code_root_restamp_pending": self.code_root_restamp_pending,
            "accept_baseline": self.accept_baseline,
            "run_dir_identity": _identity_record_to(self.run_dir_identity),
            "started_at": self.started_at,
            "policy_snapshot": self.policy_snapshot,
            "trusted_config_digest": self.trusted_config_digest,
            "current_epic": self.current_epic,
            "retro_commit_owed": self.retro_commit_owed,
            "epic_filter": self.epic_filter,
            "story_filter": self.story_filter,
            "max_stories": self.max_stories,
            "paused_reason": self.paused_reason,
            "paused_stage": self.paused_stage,
            "paused_story_key": self.paused_story_key,
            "paused_reset_at": self.paused_reset_at,
            "paused_limit_class": self.paused_limit_class,
            "finished": self.finished,
            "stopped": self.stopped,
            "crashed": self.crashed,
            "crash_error": self.crash_error,
            "run_type": self.run_type,
            "replay_of": self.replay_of,
            "worker_of": self.worker_of,
            "worker_slot": self.worker_slot,
            "worker_slots": self.worker_slots,
            "worker_base": self.worker_base,
            "owner_run": self.owner_run,
            "sweep_options_version": self.sweep_options_version,
            "sweep_options_digest": self.sweep_options_digest,
            "source": self.source,
            "spec_folder": self.spec_folder,
            "initiative": self.initiative,
            "initiative_folder": self.initiative_folder,
            "parent_initiative": self.parent_initiative,
            "ticket_epic_filter": self.ticket_epic_filter,
            "ticket_story_approvals": list(self.ticket_story_approvals),
            "ticket_epic_closures": dict(self.ticket_epic_closures),
            "ticket_epic_closure_resumed": list(self.ticket_epic_closure_resumed),
            "ticket_epic_closure_acked": list(self.ticket_epic_closure_acked),
            "store_topology": dict(self.store_topology),
            "sweep_cycle": self.sweep_cycle,
            "sweep_skipped_decisions": self.sweep_skipped_decisions,
            "sweep_dropped_decisions": self.sweep_dropped_decisions,
            "sweep_unlanded_decisions": self.sweep_unlanded_decisions,
            "sweep_ledger_in_doubt": self.sweep_ledger_in_doubt,
            "sweep_ledger_commit_owed": self.sweep_ledger_commit_owed,
            "sweep_ledger_store_publish_owed": self.sweep_ledger_store_publish_owed,
            "sweeps_triggered": self.sweeps_triggered,
            "sweeps_refused": self.sweeps_refused,
            "target_branch": self.target_branch,
            "plugin_shared": self.plugin_shared,
            "integration_queue": list(self.integration_queue),
            "integration_cursor": int(self.integration_cursor),
            "workers": {k: dict(v) for k, v in self.workers.items()},
            "draining": dict(self.draining) if self.draining is not None else None,
            "recut_pending": list(self.recut_pending),
            "overlap_latched": list(self.overlap_latched),
            "tasks": {k: t.to_dict(self.mount_project(t)) for k, t in self.tasks.items()},
        }
        if self.worker_carry is not None:
            d["worker_carry"] = dict(self.worker_carry)  # present-only
        if self.worker_repos:
            d["worker_repos"] = list(self.worker_repos)  # present-only
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RunState":
        return cls(
            run_id=d["run_id"],
            project=d["project"],
            repo_root=str(d.get("repo_root", "")),
            code_root_restamp_pending=bool(d.get("code_root_restamp_pending", False)),
            accept_baseline=bool(d.get("accept_baseline", False)),
            run_dir_identity=_identity_record_from(d.get("run_dir_identity")),
            started_at=d["started_at"],
            policy_snapshot=d.get("policy_snapshot", {}),
            trusted_config_digest=str(d.get("trusted_config_digest", "")),
            current_epic=d.get("current_epic"),
            retro_commit_owed=_optional_int(d.get("retro_commit_owed"), "retro_commit_owed"),
            epic_filter=d.get("epic_filter"),
            story_filter=d.get("story_filter"),
            max_stories=d.get("max_stories"),
            paused_reason=d.get("paused_reason"),
            paused_stage=d.get("paused_stage"),
            paused_story_key=d.get("paused_story_key"),
            paused_reset_at=d.get("paused_reset_at"),
            paused_limit_class=d.get("paused_limit_class"),
            finished=bool(d.get("finished", False)),
            stopped=bool(d.get("stopped", False)),
            crashed=bool(d.get("crashed", False)),
            crash_error=d.get("crash_error"),
            run_type=str(d.get("run_type", "story")),
            replay_of=str(d.get("replay_of", "")),
            worker_of=_optional_str(d.get("worker_of")),
            worker_slot=_optional_int(d.get("worker_slot")),
            worker_slots=_optional_int(d.get("worker_slots")),
            worker_base=_optional_str(d.get("worker_base")),
            worker_carry=_optional_dict(d.get("worker_carry")),
            worker_repos=tuple(d.get("worker_repos", ())),
            owner_run=_optional_str(d.get("owner_run")),
            sweep_options_version=int(d.get("sweep_options_version", 0)),
            sweep_options_digest=str(d.get("sweep_options_digest", "")),
            source=str(d.get("source", "sprint-status")),
            spec_folder=str(d.get("spec_folder", "")),
            initiative=str(d.get("initiative", "")),
            initiative_folder=str(d.get("initiative_folder", "")),
            parent_initiative=str(d.get("parent_initiative") or "") or None,
            ticket_epic_filter=str(d.get("ticket_epic_filter", "")),
            ticket_story_approvals=[str(r) for r in d.get("ticket_story_approvals", [])],
            ticket_epic_closures={
                str(k): str(v) for k, v in d.get("ticket_epic_closures", {}).items()
            },
            ticket_epic_closure_resumed=[str(s) for s in d.get("ticket_epic_closure_resumed", [])],
            ticket_epic_closure_acked=[str(s) for s in d.get("ticket_epic_closure_acked", [])],
            store_topology=_store_topology_from(d.get("store_topology")),
            sweep_cycle=int(d.get("sweep_cycle", 1)),
            sweep_skipped_decisions=[str(s) for s in d.get("sweep_skipped_decisions", [])],
            sweep_dropped_decisions=[str(s) for s in d.get("sweep_dropped_decisions", [])],
            sweep_unlanded_decisions=[str(s) for s in d.get("sweep_unlanded_decisions", [])],
            sweep_ledger_in_doubt=bool(d.get("sweep_ledger_in_doubt", False)),
            sweep_ledger_commit_owed=bool(d.get("sweep_ledger_commit_owed", False)),
            sweep_ledger_store_publish_owed=bool(d.get("sweep_ledger_store_publish_owed", False)),
            sweeps_triggered=[str(s) for s in d.get("sweeps_triggered", [])],
            sweeps_refused={str(k): str(v) for k, v in d.get("sweeps_refused", {}).items()},
            target_branch=str(d.get("target_branch", "")),
            plugin_shared=dict(d.get("plugin_shared", {})),
            integration_queue=[str(k) for k in d.get("integration_queue", [])],
            integration_cursor=_integration_cursor_from(d.get("integration_cursor", 0)),
            workers=_workers_from(d.get("workers")),
            draining=_draining_from(d.get("draining")),
            recut_pending=_str_list_from(d.get("recut_pending")),
            overlap_latched=_str_list_from(d.get("overlap_latched")),
            tasks={k: StoryTask.from_dict(t) for k, t in d.get("tasks", {}).items()},
        )


@dataclass(frozen=True)
class VerifyOutcome:
    ok: bool
    reason: str = ""
    severity: str = ""  # "" | "CRITICAL" | "PREFERENCE" — set when not retryable
    # fixable failures carry concrete evidence (failing command output) that a
    # feedback-driven repair session can act on; non-fixable retries start over
    fixable: bool = False
    # the failure is the run environment's, not the story's (a probe failed, a
    # verify command could not run or declared one — `env_fault_cause` says
    # which): no repair session can fix it and every
    # story shares the same commands, so it must never charge attempt budgets
    env_fault: bool = False
    # a session deliberately contradicted a state the orchestrator had already
    # established (a review revoking the sprint sign-off it advanced at dev
    # time): no further session can reconcile it, so it routes to a pause with
    # both sides named rather than to another cycle (#334)
    contradiction: bool = False
    # Whether this PASSING outcome waived the dev gate's proof-of-work check on
    # the park leg (`verify_dev`'s two-part park selector fired). The fact of the
    # waiver, not its result: `Engine._verify_dev_artifacts` journals exactly the
    # attempts this is True for, so a park that got past the dev ARTIFACT gate
    # without proving work always leaves a trace there (#676).
    #
    # Scoped to that gate at both ends, and the bound is worth stating exactly.
    # This rides only the `passed()` return, so a leg that waived proof-of-work
    # and then failed a later check INSIDE `verify_dev` — the sprint pair is the
    # reachable one — records nothing; anything wider would need the flag on the
    # failing constructors too. It says nothing at all about the stages AFTER that
    # gate: the configured `[verify]` commands, decision routing, the review loop,
    # the pre-commit workflows and the commit all run later and may still reject
    # the attempt, which is then retried or deferred with its record already
    # written. So a True here means "the artifact gate was cleared with
    # proof-of-work waived", never "this park committed".
    park_proof_skipped: bool = False
    # An OBSERVATION, never a gate: on that same waived leg, what the skipped
    # proof-of-work gate WOULD have found, measured from the same baseline and
    # under the same exclusions it would have used. `True` = nothing it counts —
    # the residue was confined to what proof-of-work already excludes, the #676
    # shape the waiver exists for. `False` = it would have found changes. `None` =
    # the probe could not answer.
    #
    # `False` is a statement about the TREE, not about a session, and the wording
    # matters because the tempting shorthand ("the park wrote real code") is a
    # claim this seam cannot make: the gate it stands in for cannot attribute
    # residue to a session either — under `isolation = "none"` a commit that
    # arrived in the shared checkout from outside the session satisfies it — so
    # the observation inherits exactly that limit rather than improving on it.
    #
    # Three things produce `None`, all of them "the probe could not answer": a
    # `GitError` (it degrades rather than escalating), a git REFUSAL such as an
    # unresolvable baseline (any rc that is not one of git's two real answers, rc
    # 128 being the everyday one — `_changes_since` reports it as unknown instead
    # of letting the gate's fail-open record a confident `False`), and an
    # attempt with no `baseline_commit` to measure from. Nothing branches on any
    # of the three.
    #
    # The two fields are deliberately separate, and collapsing them is the bug
    # this pair exists to prevent: one says a gate was waived, the other says what
    # that gate would have found. Keyed on the observation alone, an unanswerable
    # probe is indistinguishable from no waiver at all — so a park whose probe
    # faulted would go unrecorded, re-creating exactly the silence this pair ends.
    # A waived gate is recorded whatever the probe managed to say; `None` is a
    # truthful field value, not a reason to withhold the record.
    park_zero_diff: bool | None = None
    # Stories plan halts waive the same proof-of-work gate for a different
    # reason: the accepted output is the plan spec itself. Keep their observation
    # independent of the park-only pair above — the result.json `plan_halt`
    # marker remains the authority for which leg ran, while this field reports
    # only what the waived gate would have found. `True` / `False` / `None` have
    # the same no-diff / diff / unknown meanings as `park_zero_diff`.
    plan_halt_zero_diff: bool | None = None
    # A deferred-work BUNDLE's artifact-only receipt (DW-273). `True` when the
    # bundle path's proof-of-work gate found nothing it counts, the session's
    # synthesized result asserted `artifact_only: true` (the strict boolean
    # `devcontract` mints from the current session's genuine marker, exactly as
    # `park_asserted`), and a directory-scoped `git status --ignored` listing of
    # the configured `implementation_artifacts` dir held IGNORED entries (`!!`
    # records — the tracked and untracked ones are what the probe already
    # measured). Only
    # `verify.verify_dev_bundle` sets it; the sprint and stories legs never
    # consult the receipt, so on their outcomes it is always `False`.
    #
    # It is a receipt, not a waiver: the gate still ran and positively answered
    # "nothing changed" before the receipt was consulted, and what the receipt
    # proves is bounded — ignored paths carry no baseline, so the listing shows
    # only that the artifacts dir holds session-reachable content under the code
    # tree, never WHICH entry this session wrote. The assertion is the
    # load-bearing half, as it is for a park.
    artifact_only_accepted: bool = False
    # The number of ignored entries the receipt's listing held, carried to the journal
    # (`bundle-artifact-only-accepted`'s `count`). `None` whenever no receipt was
    # accepted, including on every non-bundle leg.
    artifact_only_residue: int | None = None
    # WHY an `env_fault` outcome is one (DW-523), so the pause text can name the
    # cause instead of guessing it. "" whenever `env_fault` is False. Vocabulary:
    # "probe" (an [environment] probe failed, no [verify] command ran),
    # "declared-rc" (a command exited with `[verify] env_fault_rc`), "shell-rc"
    # (rc 126/127), "cmd" (win32 cmd.exe could not run the command), "spawn"
    # (the command could not be started at all).
    env_fault_cause: str = ""

    @classmethod
    def passed(
        cls,
        *,
        park_proof_skipped: bool = False,
        park_zero_diff: bool | None = None,
        plan_halt_zero_diff: bool | None = None,
        artifact_only_accepted: bool = False,
        artifact_only_residue: int | None = None,
    ) -> "VerifyOutcome":
        return cls(
            ok=True,
            park_proof_skipped=park_proof_skipped,
            park_zero_diff=park_zero_diff,
            plan_halt_zero_diff=plan_halt_zero_diff,
            artifact_only_accepted=artifact_only_accepted,
            artifact_only_residue=artifact_only_residue,
        )

    @classmethod
    def retry(cls, reason: str, fixable: bool = False) -> "VerifyOutcome":
        return cls(ok=False, reason=reason, fixable=fixable)

    @classmethod
    def escalate(
        cls,
        reason: str,
        severity: str = "CRITICAL",
        env_fault: bool = False,
        contradiction: bool = False,
        env_fault_cause: str = "",
    ) -> "VerifyOutcome":
        return cls(
            ok=False,
            reason=reason,
            severity=severity,
            env_fault=env_fault,
            contradiction=contradiction,
            env_fault_cause=env_fault_cause,
        )

    @property
    def retryable(self) -> bool:
        return not self.ok and not self.severity
