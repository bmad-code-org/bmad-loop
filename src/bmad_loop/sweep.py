"""Deferred-work sweep: triage the ledger, decide, execute bundles.

A sweep is its own run type. One LLM triage session classifies every open
deferred-work entry (verified against actual code — ledger statuses are
unreliable); the orchestrator validates the result deterministically, asks
the human about decision items (interactive runs only), then drives each
work bundle through the inherited dev -> review -> verify -> commit pipeline.
The orchestrator performs all ledger edits it can do deterministically and
gates on the ones it delegates (verify.verify_review_bundle).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Iterable,
    Literal,
    NoReturn,
    TypeVar,
    assert_never,
)

from . import deferredwork, devcontract, gates, sprintstatus, ticketstore, verify
from .adapters.generic import _result_path, load_result_document, parse_result_document
from .bmadconfig import ProjectPaths
from .codex_trust import DAEMON_ENV_HINT
from .coordinator import (
    HOLD_PREREQUISITE_PENDING,
    free_slot,
    overlap_hold,
)
from .coordinator_flow import CoordinatorFlowMixin
from .coordinator_io import WorkerSpawner
from .engine import (
    Engine,
    RunPaused,
    _ArmedClose,
    _ledger_fault_text,
    _LedgerAnchor,
    _publication_refusal,
    _session_task_id,
)
from .escalation import (
    ADOPT_REJECTED_PREFIX,
    UsageLimitPause,
    critical_session_reason,
    display_critical_reason,
    env_fault_pause_reason,
    hook_channel_silent_pause_reason,
    no_work_pause_reason,
    parked_pause_reason,
    pause_title,
    session_failure_reason,
    usage_limit_pause,
)
from .journal import load_state
from .model import PAUSE_ESCALATION, PAUSE_STORY_GATE, Phase, StoryTask, result_mapping
from .platform_util import (
    DIR_FD_ANCHORED_WRITES,
    atomic_write_text,
    atomic_write_text_confined,
    neutralize_surrogates,
    open_dir_confined,
    safe_segment,
)
from .runs import (
    StateRootError,
    _project_of_run_dir,
    bundle_close_note,
    bundle_close_operation_id,
    events_dir_for,
    live_store_topology,
)
from .signals import attribute_events, session_events
from .statemachine import advance
from .worksource import EpicProgress, Pick, WorkSource

if TYPE_CHECKING:
    from .adapters.base import SessionResult
    from .plugins import HookContext


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class MissingLedgerEntriesError(Exception):
    """`_write_intent` refused to brief a bundle whose ids are not all in the
    ledger (DW-252). `ids` names every bundle id with NO parsed entry at all — a
    present-but-closed entry is still emitted verbatim and is not missing.

    Raised BEFORE any side effect: no `bundles/<dirname>/` directory, no file.
    An intent document briefs a dev session; an empty "Ledger entries (verbatim)"
    section briefed it on nothing, and the session was spent anyway.

    A plain `Exception` on purpose, never `OSError` or `ValueError`: the arms
    around the two writers catch `OSError` for the file's own I/O, and a subclass
    would be swallowed by exactly the handler this refusal must escape."""

    def __init__(self, ids: tuple[str, ...]) -> None:
        self.ids = ids
        super().__init__(f"no ledger entry for {', '.join(ids)}")


class _MigrationRecordInvalid(Exception):
    """Internal signal for a recovery record rejected before escalation I/O."""


TRIAGE_KEY = "sweep-triage"
# Every cycle's triage task key: ``sweep-triage`` for cycle 1, ``sweep-triage-<n>``
# after (`_ensure_triage`'s suffix).
TRIAGE_KEY_RE = re.compile(r"^sweep-triage(?:-[1-9][0-9]*)?\Z")
TRIAGE_WORKFLOW = "deferred-sweep-triage"
MIGRATE_KEY = "sweep-migrate"
MIGRATE_WORKFLOW = "deferred-sweep-migrate"
_MIGRATION_RECOVERY_FORMAT = 1
_MIGRATE_BASELINE_RECORD = "migrate-baseline.md"
_MIGRATE_REWRITE_RECORD = "migrate-rewrite.md"
_MIGRATE_MANIFEST_RECORD = "migrate-manifest.json"
_MIGRATE_RESULT_RECORD = "migrate-result.json"
_LedgerCommitOutcome = Literal["committed", "clean", "refused", "unavailable"]
BUNDLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}\Z")
_BUNDLE_NAME_MAX_LENGTH = 40
_BUNDLE_NAME_INITIAL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_BUNDLE_NAME_SAFE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
# the inverse of SweepEngine._bundle_key: "dw-<name>" (cycle 1) / "dw<N>-<name>".
# A cycle-1 key always has "-" straight after "dw", so the cycle group matches
# empty and the split stays unambiguous even for a bundle named "2fix".
BUNDLE_KEY_RE = re.compile(r"^dw(\d*)-(.+)\Z")
# The token `_write_intent` emits and `_bundle_intent_reason` parses back out of
# a persisted intent.md. One definition so the writer and the grader cannot drift.
_INTENT_DW_IDS_PREFIX = "dw_ids: "
DECISION_EFFECTS = ("build", "close", "keep-open")
SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
DW_ID_RE = re.compile(r"DW-\d+\Z")


def decimal_digits_key(value: str) -> tuple[int, str]:
    """Order arbitrary-length Unicode decimal text without converting to ``int``."""
    normalized = "".join(str(unicodedata.decimal(char)) for char in value)
    normalized = normalized.lstrip("0") or "0"
    return len(normalized), normalized


def increment_decimal_digits(value: str) -> str:
    """Normalize and increment arbitrary-length Unicode decimal text."""
    ascii_value = "".join(str(unicodedata.decimal(char)) for char in value)
    digits = list(ascii_value.lstrip("0") or "0")
    carry = 1
    for index in range(len(digits) - 1, -1, -1):
        if not carry:
            break
        if digits[index] == "9":
            digits[index] = "0"
        else:
            digits[index] = chr(ord(digits[index]) + 1)
            carry = 0
    if carry:
        digits.insert(0, "1")
    return "".join(digits)


# The three lines `_return_after_decisions` shows a human, as whole named constants
# joined explicitly. Assembling any of them at the call site out of adjacent string
# literals is what this avoids: a reflow can silently re-bind a trailing literal
# to one arm of a conditional, and these are the only strings that phase prints.
# Neither failure line leads with the success glyph — a `✓` in front of a
# miss reads as success at a glance — and both name the journal kind an operator
# greps for, since the answers really are saved and only the ledger is short.
_HANDBACK_TAIL = "sweep continues in the background"
_HANDBACK_RECORDED = " ".join(["✓ decisions recorded —", _HANDBACK_TAIL])
_HANDBACK_LEDGER_MISS = " ".join(
    [
        "! answers saved, but not every decision reached the deferred-work ledger",
        "(see sweep-decision-effect-unavailable in the journal) —",
        _HANDBACK_TAIL,
    ]
)
# A fault on the last decision attempt or in the close phase requires repair.
# A later successful decision clears only the decision phase's doubt.
_HANDBACK_LEDGER_HALTED = " ".join(
    [
        "! answers saved, but the deferred-work ledger is not fit to publish",
        "(see sweep-resolved-close-unavailable, sweep-decision-effect-unavailable,",
        "sweep-ledger-commit-refused or sweep-ledger-commit-unavailable in the journal) —",
        "repair the ledger and re-run",
    ]
)
# The scalars a stored answer's consumers read as strings, split by WHO reads them.
# `_agreeing_option` runs on both `_materialize_bundles` lanes, so `key`/`label` are
# consumed whatever the effect; `intent`/`bundle_name` are read by the BUILD lane
# alone. Order within each tuple is the order a defect is reported in.
_ANSWER_STR_FIELDS = ("key", "label")
_BUILD_ANSWER_STR_FIELDS = ("intent", "bundle_name")


def unusable_answer_reason(value: Any, *, allow_close: bool) -> str | None:
    """Why `value` is not a usable persisted decision answer, or None when it is.

    ONE schema for the two readers of a stored answer — `SweepEngine._decisions_phase`'s
    read loops and `decisions.pending_missed_decisions` — because they have to agree
    (DW-142): a value one accepted and the other rejected was an id that either got
    silently ignored by every sweep while this command counted it answered, or the
    reverse. The returned string is the `malformed` row's reason, so it names ids,
    fields and TYPE names only, never a stored answer's prose.

    The checks are exactly what the consumers assume, no more — because rejecting is
    not free: an answer refused here stops being seeded, and for `keep-open` that
    means it stops SUPPRESSING bundles, so a later cycle can bundle and build work
    the human explicitly asked to leave alone. A field is therefore screened only
    where a reader of THIS effect actually consumes it.

    `effect` must be a recognized `DECISION_EFFECTS` member because
    `_materialize_bundles` routes on it and an unrecognized one matches no lane — the
    answer counts as given while nothing acts on it. `key` and `label`, when present,
    must be strings for every effect: `_agreeing_option` reads both and runs on both
    lanes. `intent` and `bundle_name` are screened for `build` ONLY, the sole lane
    that reads them — a list `intent` used to reach `Bundle.intent` as its truthy
    Python repr and ship into a dev session (DW-141), while the same corrupt field on
    a keep-open answer is inert prose no reader touches. Fields no reader consumes
    (`resolution`, `answered_at`) are not validated for any effect.

    `close` is usable for the RUN store (`allow_close=True`) even though
    `record_pre_answer` never stores it: the interactive writer in
    `_decisions_phase` records `effect: "close"` for a decision answered `close`
    this run, so rejecting it would re-ask a decision the human already answered
    inside the same run. That justification does NOT transfer to the project store
    (DW-147): `apply_pre_answer` applies a `close` to the LEDGER and deliberately
    skips `record_pre_answer`, so no legitimate producer writes one there — a
    `close` in `.bmad-loop/decisions.json` is hand-seeded or corrupt, and it used
    to be counted answered by every reader while matching NO `_materialize_bundles`
    lane (which needs `build` or `keep-open`), leaving the id never built, never
    closed and never re-offered. Hence the store, not the reader, selects the gate:
    `allow_close` is keyword-only and has no default, so a future reader has to
    state which store it is reading rather than inherit the wrong answer silently.

    Rejecting is never a repair — the caller keeps the value and re-publishes it
    unchanged; see `_decisions_phase`'s `unusable` map and `load_pre_answers`."""
    if not isinstance(value, dict):
        return f"not a JSON object: {type(value).__name__}"
    if "effect" not in value:
        return "effect missing"
    effect = value["effect"]
    if not isinstance(effect, str) or effect not in DECISION_EFFECTS:
        return "effect not recognized"
    if effect == "close" and not allow_close:
        return "effect close not accepted from this store"
    fields = _ANSWER_STR_FIELDS
    if effect == "build":
        fields += _BUILD_ANSWER_STR_FIELDS
    for field in fields:
        if field in value and not isinstance(value[field], str):
            return f"{field} not a string: {type(value[field]).__name__}"
    return None


def _answer_str(answer: dict[str, Any], field: str) -> str:
    """A stored answer's scalar read as a string, or "" when it is anything else.

    `str(answer.get(field, ""))` was the old spelling and it never failed: a list
    became "['a', 'b']" and a dict "{...}" — truthy prose no human authored, which
    the build lane then shipped as a `Bundle.intent` (DW-141). "" instead, so each
    site's EXISTING fallback chain handles it: an agreeing option's value, then the
    site's own default or its drop cause. No new branch, no new drop cause.

    Defense-in-depth, not the production path: `_decisions_phase` already rejects
    at the read site (`unusable_answer_reason`) every field a reader of that effect
    consumes, so in production each site here only ever sees strings. It stays
    because the test suite hands `_materialize_bundles` a map directly, past that
    read site — the same reason each lane holds its own `isinstance` guard."""
    value = answer.get(field)
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class _BundleNameRepair:
    field: str
    original: str
    normalized: str


def _normalize_bundle_names(rj: dict[str, Any] | None) -> tuple[_BundleNameRepair, ...]:
    """Truncate overlong bundle-name fields only when their shape is already safe.

    Total on any input (DW-181): a non-mapping document answers `()` with no
    repairs rather than raising out of `.get`. Same totality as the
    `escalation._escalation_list` twin and for the same reason -- callers'
    totality over parseable JSON. DW-181 wrote both guards while
    `Engine._run_session` still dereferenced `result.result_json.get(...)`
    behind an `is not None` check alone, so a truthy non-mapping raised there
    before any sweep lane reached here; DW-206 routed that frame through
    `model.result_mapping`, and the triage lane now runs to this guard. It
    calls this one line ahead of `validate_triage`, which names the wrong shape
    on the existing `errors` channel.

    Kept as its own `isinstance` rather than delegated to `result_mapping`, so
    the ablation still proves this function total on its own.
    """
    if not isinstance(rj, dict):
        return ()

    repairs: list[_BundleNameRepair] = []

    def truncated(raw: Any, field: str) -> str | None:
        if not isinstance(raw, str) or len(raw) <= _BUNDLE_NAME_MAX_LENGTH:
            return None
        if raw[0] not in _BUNDLE_NAME_INITIAL_CHARS or any(
            char not in _BUNDLE_NAME_SAFE_CHARS for char in raw[1:]
        ):
            return None
        normalized = raw[:_BUNDLE_NAME_MAX_LENGTH]
        repairs.append(_BundleNameRepair(field, raw, normalized))
        return normalized

    def normalize(container: dict[str, Any], key: str, field: str) -> None:
        normalized = truncated(container.get(key), field)
        if normalized is not None:
            container[key] = normalized

    bundles = rj.get("bundles", [])
    if isinstance(bundles, list):
        for bundle_index, bundle in enumerate(bundles):
            if not isinstance(bundle, dict):
                continue
            normalize(bundle, "name", f"bundles[{bundle_index}].name")
            # An `after` member names a bundle, so it truncates exactly as that
            # name does: otherwise a reference to an overlong name would no
            # longer match the (truncated) name it points at.
            after: Any = bundle.get("after", [])
            if isinstance(after, list):
                members: list[Any] = after
                for after_index, member in enumerate(members):
                    normalized = truncated(member, f"bundles[{bundle_index}].after[{after_index}]")
                    if normalized is not None:
                        members[after_index] = normalized

    decisions = rj.get("decisions", [])
    if isinstance(decisions, list):
        for decision_index, decision in enumerate(decisions):
            if not isinstance(decision, dict):
                continue
            options = decision.get("options", [])
            if not isinstance(options, list):
                continue
            for option_index, option in enumerate(options):
                if isinstance(option, dict):
                    normalize(
                        option,
                        "bundle_name",
                        f"decisions[{decision_index}].options[{option_index}].bundle_name",
                    )
    return tuple(repairs)


# ------------------------------------------------------------- triage plan


@dataclass(frozen=True)
class ResolvedEntry:
    id: str
    evidence: str


@dataclass(frozen=True)
class Bundle:
    name: str
    dw_ids: tuple[str, ...]
    intent: str
    decision_note: str = ""  # human-decision context appended to the intent file
    # Names of EARLIER bundles in the same plan this one builds on; it runs only
    # once every one of them has landed (DONE) this run.
    after: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionOption:
    key: str
    label: str
    effect: str  # build | close | keep-open
    intent: str = ""  # required when effect == "build"
    resolution: str = ""  # optional when effect == "close"
    bundle_name: str = ""  # optional name override for the built bundle


@dataclass(frozen=True)
class Decision:
    id: str
    question: str
    context: str
    options: tuple[DecisionOption, ...]
    recommendation: str

    def option(self, key: str) -> DecisionOption | None:
        for opt in self.options:
            if opt.key == key:
                return opt
        return None


@dataclass(frozen=True)
class TriagePlan:
    open_ids: frozenset[str]
    already_resolved: tuple[ResolvedEntry, ...] = ()
    bundles: tuple[Bundle, ...] = ()
    blocked: tuple[tuple[str, str], ...] = ()  # (id, blocker)
    skip: tuple[tuple[str, str], ...] = ()  # (id, reason)
    decisions: tuple[Decision, ...] = ()


@dataclass(frozen=True)
class SweepSelection:
    selected: tuple[deferredwork.DWEntry, ...]
    excluded: tuple[deferredwork.DWEntry, ...]
    missing_severity: tuple[deferredwork.DWEntry, ...] = ()


def select_entries(
    entries: Iterable[deferredwork.DWEntry],
    *,
    only_ids: tuple[str, ...] | None = None,
    min_severity: str | None = None,
    validate_only: bool = False,
) -> SweepSelection:
    """Select from canonical open entries without changing the ledger parser's universe."""
    if only_ids is not None and min_severity is not None:
        raise ValueError("--only cannot combine with --min-severity")
    if only_ids is not None:
        if not only_ids:
            raise ValueError("--only requires at least one DW-<n> id")
        malformed = [dw_id for dw_id in only_ids if not DW_ID_RE.fullmatch(dw_id)]
        if malformed:
            raise ValueError("--only contains malformed ids: " + ", ".join(malformed))
    if min_severity is not None and min_severity not in SEVERITY_ORDER:
        raise ValueError("--min-severity must be one of: " + ", ".join(SEVERITY_ORDER))
    open_entries = tuple(entry for entry in entries if entry.open)
    if only_ids is not None:
        open_ids = {entry.id for entry in open_entries}
        unavailable = [dw_id for dw_id in only_ids if dw_id not in open_ids]
        if validate_only and unavailable:
            raise ValueError("--only ids must exist and be open: " + ", ".join(unavailable))
        requested = set(only_ids)
        return SweepSelection(
            selected=tuple(entry for entry in open_entries if entry.id in requested),
            excluded=tuple(entry for entry in open_entries if entry.id not in requested),
        )
    if min_severity is not None:
        floor = SEVERITY_ORDER[min_severity]
        missing = tuple(entry for entry in open_entries if entry.severity is None)
        selected = tuple(
            entry
            for entry in open_entries
            if entry.severity is not None and SEVERITY_ORDER[entry.severity] >= floor
        )
        selected_ids = {entry.id for entry in selected}
        return SweepSelection(
            selected=selected,
            excluded=tuple(entry for entry in open_entries if entry.id not in selected_ids),
            missing_severity=missing,
        )
    return SweepSelection(selected=open_entries, excluded=())


def _plan_str(container: dict[str, Any], field: str, where: str, errors: list[str]) -> str | None:
    """One LLM-authored free-text scalar off a triage plan, or None when it is
    not a string — the plan-input twin of `unusable_answer_reason` (DW-148).

    `str(value)` was the old spelling and it never failed: a list `intent`
    became the truthy repr "['do', 'x']", which satisfied the
    `effect == "build" and not intent` gate, landed in `DecisionOption.intent`
    and rode into `Bundle.intent`, `intent.md` and a dev session — the DW-141
    harm, on the plan surface instead of the persisted-answer store. A malformed
    plan is REFUSED and re-driven instead, through the `errors` channel that
    already exists; there is no repair path and no new drop cause.

    The message names a POSITION, or the decision id when that id is itself a
    string, plus the field and the type name only — never the offending value's
    prose, the same rule and the same wording as `unusable_answer_reason`. Since
    DW-157 a decision-level message can name the decision's own position too,
    when its `id` is not a string.

    Callers thread the `None` through rather than falling back to "": "" would
    re-enter the field's own empty/invalid-value branch and double-report, and
    one error per fault is the convention here (see
    `test_validate_triage_reports_one_error_when_a_name_fails_both_gates`). The
    dataclasses are constructed with `value or ""` at the end.

    The fields screened here: bundle `name` and `intent`; option `key` (DW-156),
    `effect`, `intent`, `label`, `resolution` and `bundle_name`; decision
    `question` (DW-156), `recommendation` and `context`. Everything else off a
    triage plan — the decision, section and `dw_ids` identifiers,
    `already_resolved.evidence`, `blocked.blocker`, `skip.reason` — keeps its
    `str(...)` treatment deliberately.

    `key` and `question` joined the screened set under DW-156 for their LIVE
    unscreened sinks, including operator-facing and journaled consumers:
    `question` is printed by `DecisionPrompter.ask`, announced by `gates.notify`,
    written to the `decision-pending` journal record and listed
    by `bmad-loop decisions --list`; `key` is printed among the options there,
    persisted into the answer store and written to `decision-answered`. Both also
    reach `Bundle.decision_note` and so `intent.md`. That path already screened
    `key`: `_materialize_bundles` takes the option key only when `_agreeing_option`
    matched it against the answer-store-screened `answer_key`. The agreement
    check does not screen `question`, whose type check here closes that path."""
    value = container.get(field, "")
    if isinstance(value, str):
        return value
    errors.append(f"{where}: {field} not a string: {type(value).__name__}")
    return None


def _plan_list(
    container: dict[str, Any], field: str, where: str, errors: list[str]
) -> list[Any] | None:
    """One list-shaped container off a triage plan, or None when it is not a
    list — the container twin of :func:`_plan_str` (DW-155/DW-158).

    Every one of these sites used to iterate `container.get(field, [])`
    unscreened, so a JSON `null` (the likeliest wrong shape an LLM emits) raised
    `TypeError: 'NoneType' object is not iterable` straight out of
    `validate_triage` — past `_ensure_triage`'s live-session call site, which has
    no guard of its own, and past `decisions.pending_missed_decisions`, whose
    read loop catches only decode faults. A malformed plan is REFUSED through the
    `errors` channel that already exists; there is no repair path, and the caller
    never sees a `[]` fallback it could mistake for an empty section.

    `None` (not `[]`) is threaded for the reason `_plan_str` threads it rather
    than "": `[]` would re-enter the field's own emptiness/arity branch and
    double-report one fault (`bundle ... has no dw_ids`, `decision ... needs at
    least 2 options`). One error per fault is the convention here.

    The message names a POSITION (or the decision id, when that id is itself a
    string — since DW-157 a decision-level message can name the decision's own
    position instead) and the type name only, never the offending value's prose —
    these strings reach a journal. `where` is "" for a top-level section, whose
    field name already locates it.
    """
    value = container.get(field, [])
    if isinstance(value, list):
        return value
    prefix = f"{where}: " if where else ""
    errors.append(f"{prefix}{field} not a list: {type(value).__name__}")
    return None


def _plan_mapping(item: Any, where: str, errors: list[str]) -> dict[str, Any] | None:
    """One object-shaped member of a triage plan's list section — or of the
    result.json `mapping` list `validate_migration` walks, its second calling
    function since DW-190 — or None when it is not an object (DW-155/DW-158).

    Two unlike faults, one screen. In `validate_triage` each member loop called
    `.get` on whatever the list held, so a `null` or a bare string member raised
    `AttributeError` out of that validator and every caller of it; there
    `_normalize_bundle_names` runs first and already carries exactly this guard
    on the same members, so this is the check the validator was missing, not a
    new policy. `validate_migration`'s mapping loop has no such pre-pass and
    never crashed: it substituted `""` for the member's absent key and
    mis-diagnosed the shape fault as `mapping invents unknown key ''` (DW-190).

    Callers `continue` past a `None` while enumerating the RAW list, so a dropped
    member does not renumber the positions its siblings report. As with
    :func:`_plan_str` the message carries the position and the type name only.
    """
    if isinstance(item, dict):
        return item
    errors.append(f"{where} not an object: {type(item).__name__}")
    return None


def _plan_identifier(raw: Any, where: str, label_prefix: str) -> tuple[str, str, str]:
    """The three shapes one plan identifier takes: `(dw_id, shown, label)` —
    the IDENTITY, the bare subject a message interpolates, and the same subject
    behind its section prefix (DW-157/DW-171).

    The identity is `str(raw)` and stays that way: `id` members are deliberately
    NOT type-checked (the DW-145/148 Never clause), so what validates and what is
    refused is unchanged by this helper. What is screened is what gets PRINTED. An
    object-valued `id` would otherwise interpolate its own stringified contents
    into every message its loop emits, and this module promises those carry a
    POSITION and the type name only, never the offending value's prose — these
    strings reach a journal.

    A `str` id (the empty string included, since the fallback is keyed on the TYPE
    and not on truthiness) keeps today's wording byte for byte: `shown` is the id
    itself and `label` is `f"{label_prefix} {raw}"`. A non-string one is named by
    its position in both.

    `shown` and `label` are separate values because the two display shapes are:
    `claim`'s `appears in both` prints the subject BARE, while the loops'
    `has no evidence` / `names no blocker` / `gives no reason` / `has no question`
    messages print it behind a section prefix. For a string id the two collapse to
    the strings each site emitted before.

    The two BARE-only callers — a bundle's `dw_ids` members (DW-178) and
    `validate_migration`'s `mapping[i].dw_id` (DW-180) — have no section-prefixed
    message at all, so they pass `label_prefix=""` and discard `label`. Sites that
    print the subject `repr`-QUOTED are not this helper's: `mapping invents unknown
    key {k!r}` and `mapping repeats key {k!r}` go through `_shown_value`. Those stay
    byte-identical for a STRING key only, which is the whole of the parity this
    module promises: the old spelling was `repr(str(raw))`, so a non-string SCALAR
    key that printed `'5'` or `'None'` now prints `5` or `None` unquoted. That is
    accepted — `_shown_value(str(raw))` would restore the quoting only by putting an
    object key's stringified prose back into the message, which is the leak.
    `validate_migration`'s `manifest says ..., ledger disagrees` needs neither
    helper: it is reachable only once `source` AND `target` are both non-`None`,
    which proves its key is a genuine manifest key and its id a genuine ledger id —
    both strings by construction.
    """
    if isinstance(raw, str):
        return raw, raw, f"{label_prefix} {raw}"
    shown = f"{where} (id not a string: {type(raw).__name__})"
    return str(raw), shown, shown


def _shown_value(value: Any) -> str:
    """One LLM-authored value as a diagnostic prints it (DW-171).

    `repr` is kept for the flat scalars — `got None` and `got 'wrong'` are pinned
    wording. What that buys is NOT a length bound: an LLM-authored string is
    printed verbatim and can be arbitrarily long, which the byte-for-byte rule
    freezes here deliberately. What it buys is that a flat scalar has no NESTED
    structure to expose, and nesting is exactly the harm this screens: an object-
    or list-valued field used to print its whole contents — its keys included —
    into a message that reaches the journal. So anything non-scalar is named by
    its type alone.
    """
    if value is None or isinstance(value, (str, int, float)):
        return repr(value)
    return f"a {type(value).__name__}"


def adopt_marker_path(run_dir: Path, key: str) -> Path:
    """Where ``resolve --adopt-result`` (DW-642) records the operator's confirmed
    adoption of triage task ``key``'s result.json, for the resumed sweep engine to
    consume. Named ``adopt-<key>.json`` so it never matches the ``triage*.json``
    cache glob `decisions` reads."""
    return run_dir / f"adopt-{key}.json"


def triage_attempt_id(task: StoryTask) -> str:
    """The session task id of ``task``'s current triage attempt — the id
    `_run_session` minted for it, so its ``tasks/<id>/result.json`` is the
    attempt's own artifact. Valid while the task still carries that attempt's
    ``attempt``/``generation``, i.e. before the ESCALATED restart re-arms it."""
    attempt_id = _session_task_id(task.story_key, "triage", task.attempt, task.generation)
    return attempt_id


def triage_artifact_path(run_dir: Path, task_id: str) -> Path:
    """Where triage attempt ``task_id``'s ``result.json`` lives: the adapter's own
    read-back location under ``<run_dir>/tasks``."""
    return _result_path(run_dir / "tasks", task_id)


@dataclass(frozen=True)
class TriageArtifact:
    """One read of a triage attempt's ``result.json`` (DW-642): the raw bytes'
    sha256 and the stat taken on the same open file, plus the parsed document."""

    path: Path
    sha256: str
    mtime_ns: int
    size: int
    doc: dict[str, Any]


def read_triage_artifact(run_dir: Path, task_id: str) -> TriageArtifact | None:
    """Read ``<run_dir>/tasks/<task_id>/result.json`` once, hashing and parsing the
    same bytes: None when no regular file is there; ``OSError``, ``ValueError``
    (undecodable, unparseable, a non-object top level) or ``RecursionError`` for a
    present document the completion read-back would refuse
    (`parse_result_document`). The parsed document is not validated."""
    path = triage_artifact_path(run_dir, task_id)
    # `stat()` + `S_ISREG` as `load_result_document` does (DW-224).
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(mode):
        return None
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            return None
        raw = handle.read()
    doc = parse_result_document(raw.decode("utf-8"))
    return TriageArtifact(
        path=path,
        sha256=hashlib.sha256(raw).hexdigest(),
        mtime_ns=st.st_mtime_ns,
        size=len(raw),
        doc=doc,
    )


def validate_triage(
    rj: dict[str, Any] | None, expected_open_ids: set[str] | None
) -> tuple[TriagePlan | None, list[str]]:
    """Deterministic validation of the triage session's result.json. Returns
    (plan, []) or (None, errors). expected_open_ids=None skips the ledger
    equality check (used when reloading a previously validated plan)."""
    errors: list[str] = []
    if rj is None:
        rj = {}
    if not isinstance(rj, dict):
        # `rj = rj or {}` substituted only on a FALSY document, so every other
        # wrong-shape top level -- a list, a string, a number -- reached `.get`
        # and raised `AttributeError` out of every caller (DW-155). Refused
        # through the same channel as any other malformed plan, and BEFORE
        # `_normalize_bundle_names`, which also assumes a mapping.
        return None, [f"triage result not a JSON object: {type(rj).__name__}"]
    _normalize_bundle_names(rj)
    if rj.get("workflow") != TRIAGE_WORKFLOW:
        return None, [
            f"workflow must be {TRIAGE_WORKFLOW!r}: got {_shown_value(rj.get('workflow'))}"
        ]

    raw_open_ids = _plan_list(rj, "open_ids", "", errors)
    if raw_open_ids is None:
        # Early return, like the `workflow` and open-set-mismatch refusals around
        # it: the ledger-equality check below has nothing left to compare.
        return None, errors
    # Identity is `str(i)`, unchanged — the comparison below is byte for byte the
    # one it always was. What is derived alongside it is the DISPLAY name for each
    # claimed id, from the RAW member: `invented` is the half of the mismatch that
    # comes from the PLAN (`missed` comes from the ledger and is strings by
    # construction), so an object-valued `open_ids` member used to print its own
    # contents into a journaled message. First occurrence wins, so a duplicate
    # cannot rename the position its first spelling reported (DW-171).
    shown_open: dict[str, str] = {}
    for open_index, raw_open in enumerate(raw_open_ids):
        claimed_id = str(raw_open)
        if claimed_id in shown_open:
            continue
        shown_open[claimed_id] = (
            raw_open
            if isinstance(raw_open, str)
            else f"open_ids[{open_index}] (not a string: {type(raw_open).__name__})"
        )
    claimed_open = set(shown_open)
    if expected_open_ids is not None and claimed_open != expected_open_ids:
        missed = sorted(expected_open_ids - claimed_open)
        invented = sorted(shown_open[i] for i in claimed_open - expected_open_ids)
        return None, [
            "open_ids do not match the ledger's open entries"
            + (f"; missing: {', '.join(missed)}" if missed else "")
            + (f"; not open in the ledger: {', '.join(invented)}" if invented else "")
        ]
    universe = expected_open_ids if expected_open_ids is not None else claimed_open

    seen: dict[str, str] = {}  # id -> category that claimed it

    def claim(dw_id: str, category: str, subject: str) -> None:
        """`dw_id` is the plan's identity and keys `seen`; `subject` is what the
        error PRINTS. All five id-bearing loops pass an explicit subject derived
        by `_plan_identifier` — `decisions` (DW-157), `already_resolved`,
        `blocked`, `skip` (DW-171) and `bundles` (DW-178, which claims each
        member of `dw_ids` and names it `bundles[i] dw_ids[j]`) — so an
        object-valued `id` is named by its position instead of by its own
        stringified contents. Every one of them keeps `str(...)` as the IDENTITY
        that keys `seen` (the DW-145/148 Never clause); only the display is
        screened. `subject` is REQUIRED rather than defaulting to `dw_id`: that
        default is exactly how DW-178 happened — the bundles loop silently took
        it, and neither DW-157 nor DW-171 noticed the omission — so a sixth
        id-bearing loop must now name its subject or fail to typecheck rather
        than fail quietly. Byte-identical
        wording for a STRING id comes from `_plan_identifier`, which returns the
        id itself as the subject, not from any fallback here."""
        if dw_id not in universe:
            errors.append(f"{category} references unknown/closed id {subject}")
        elif dw_id in seen:
            errors.append(f"{subject} appears in both {seen[dw_id]} and {category}")
        else:
            seen[dw_id] = category

    resolved = []
    for resolved_index, raw_resolved in enumerate(
        _plan_list(rj, "already_resolved", "", errors) or []
    ):
        item = _plan_mapping(raw_resolved, f"already_resolved[{resolved_index}]", errors)
        if item is None:
            continue
        dw_id, id_shown, resolved_label = _plan_identifier(
            item.get("id", ""), f"already_resolved[{resolved_index}]", "already_resolved"
        )
        evidence = str(item.get("evidence", "")).strip()
        claim(dw_id, "already_resolved", id_shown)
        if not evidence:
            errors.append(f"{resolved_label} has no evidence")
        resolved.append(ResolvedEntry(dw_id, evidence))

    bundles = []
    names: set[str] = set()
    for bundle_index, raw_bundle in enumerate(_plan_list(rj, "bundles", "", errors) or []):
        # Positional, not by name: the name itself may be the non-string field,
        # so it cannot be the thing that identifies the bundle in an error. Same
        # label shape as `_normalize_bundle_names`, which ran above. Enumerating
        # the RAW list is what keeps a dropped member from renumbering its
        # siblings' positions.
        where = f"bundles[{bundle_index}]"
        item = _plan_mapping(raw_bundle, where, errors)
        if item is None:
            continue
        name = _plan_str(item, "name", where, errors)
        # `repr(name)` for every message that already named the bundle by name;
        # the position stands in when there is no name to print.
        label = repr(name) if name is not None else where
        if name is not None:
            if not BUNDLE_NAME_RE.match(name):
                errors.append(f"bundle name {name!r} invalid (want {BUNDLE_NAME_RE.pattern})")
            # The one rule BUNDLE_NAME_RE cannot express. A cycle-1 bundle's name IS its
            # directory (`_write_intent`), and the reserved Windows device basenames --
            # CON, NUL, AUX, PRN, COM<N>, LPT<N> -- are `[a-z0-9-]`-legal names that no
            # Windows filesystem will accept as one (matched case-insensitively, so
            # lowercase is no reprieve). Testing `safe_segment` identity rather than a
            # hand-written device list keeps this gate in lockstep with the sanitizer
            # that defines the set: the identical idiom, for the identical reason, as
            # `runs.is_valid_run_id`. Guarded on the match above so one bad name yields
            # one error and not two.
            if BUNDLE_NAME_RE.match(name) and safe_segment(name) != name:
                errors.append(f"bundle name {name!r} is not a legal path segment")
            if name in names:
                errors.append(f"duplicate bundle name {name!r}")
        # Snapshot BEFORE registering this bundle: `after` may name only bundles
        # listed earlier, which also rules out cycles by construction.
        earlier = frozenset(names)
        # Only a string name is registered, so a type-failed bundle is invisible
        # to the option loop's `bundle_name in names` duplicate check. That gap
        # is covered by the refusal: its type error is already in `errors`, and a
        # non-empty `errors` returns `(None, errors)` before any duplicate could
        # matter.
        if name is not None:
            names.add(name)
        raw_dw_ids = _plan_list(item, "dw_ids", where, errors)
        # MEMBERS keep their `str(...)` treatment (DW-148 drew that line); only
        # the container is shape-checked. What `_plan_identifier` adds on top of
        # that identity is the DISPLAY name (DW-178): `dw_ids` below is still the
        # `str(...)` list, and still what feeds `Bundle` and the "has no dw_ids"
        # guard, while `claim` now prints an object-valued member by its POSITION
        # instead of its own stringified contents -- these messages reach the
        # journal. Enumerating the RAW list keeps positions stable, and the
        # `label_prefix` return is unused here because neither message `claim`
        # emits is section-prefixed. Guarded on the check having passed so a
        # `null` list does not also report "has no dw_ids".
        members = [
            _plan_identifier(raw_member, f"{where} dw_ids[{member_index}]", "")
            for member_index, raw_member in enumerate(raw_dw_ids or [])
        ]
        dw_ids = [identity for identity, _shown, _member_label in members]
        if raw_dw_ids is not None and not dw_ids:
            errors.append(f"bundle {label} has no dw_ids")
        for dw_id, id_shown, _member_label in members:
            claim(dw_id, f"bundle {label}", id_shown)
        intent = _plan_str(item, "intent", where, errors)
        if intent is not None:
            intent = intent.strip()
            if not intent:
                errors.append(f"bundle {label} has no intent")
        after: list[str] = []
        for after_index, ref in enumerate(_plan_list(item, "after", where, errors) or []):
            # Each check `continue`s, so one bad member reports one error. The
            # non-string message names the type only, never the value.
            if not isinstance(ref, str):
                errors.append(f"{where} after[{after_index}] not a string: {type(ref).__name__}")
                continue
            if name is not None and ref == name:
                errors.append(f"bundle {label} cannot be after itself")
                continue
            if ref in after:
                errors.append(f"bundle {label} names {ref!r} in after twice")
                continue
            if ref not in earlier:
                errors.append(
                    f"bundle {label} after names {ref!r}, which is not an earlier bundle"
                    " in this plan"
                )
                continue
            after.append(ref)
        bundles.append(Bundle(name or "", tuple(dw_ids), intent or "", after=tuple(after)))

    blocked = []
    for blocked_index, raw_blocked in enumerate(_plan_list(rj, "blocked", "", errors) or []):
        item = _plan_mapping(raw_blocked, f"blocked[{blocked_index}]", errors)
        if item is None:
            continue
        dw_id, id_shown, blocked_label = _plan_identifier(
            item.get("id", ""), f"blocked[{blocked_index}]", "blocked"
        )
        blocker = str(item.get("blocker", "")).strip()
        claim(dw_id, "blocked", id_shown)
        if not blocker:
            errors.append(f"{blocked_label} names no blocker")
        blocked.append((dw_id, blocker))

    skip = []
    for skip_index, raw_skip in enumerate(_plan_list(rj, "skip", "", errors) or []):
        item = _plan_mapping(raw_skip, f"skip[{skip_index}]", errors)
        if item is None:
            continue
        dw_id, id_shown, skip_label = _plan_identifier(
            item.get("id", ""), f"skip[{skip_index}]", "skip"
        )
        reason = str(item.get("reason", "")).strip()
        claim(dw_id, "skip", id_shown)
        if not reason:
            errors.append(f"{skip_label} gives no reason")
        skip.append((dw_id, reason))

    decisions = []
    for decision_index, raw_decision in enumerate(_plan_list(rj, "decisions", "", errors) or []):
        item = _plan_mapping(raw_decision, f"decisions[{decision_index}]", errors)
        if item is None:
            continue
        raw_id = item.get("id", "")
        # Still the plan's identity, and still NOT type-checked: it keys `seen`
        # and becomes `Decision.id` (the DW-145/148 Never clause stands). What is
        # screened is what gets PRINTED. An object-valued `id` would otherwise
        # interpolate its own stringified contents into every message this loop
        # emits, and this module promises they carry type names only — these
        # reach a journal. So the two display shapes are derived ONCE, from the
        # raw value: a string id (the empty string included) keeps today's
        # wording byte for byte, a non-string one is named by its position.
        # `id_shown` is the bare subject `claim` interpolates; `decision_label`
        # is the prefix every other message in the loop carries (DW-157). The
        # derivation itself lives in `_plan_identifier`, shared with the three
        # section loops above since DW-171 — one definition of the idiom, not two.
        dw_id, id_shown, decision_label = _plan_identifier(
            raw_id, f"decisions[{decision_index}]", "decision"
        )
        claim(dw_id, "decisions", id_shown)
        # Type-checked rather than `str(...)`-ed (DW-156) for its live unscreened
        # sinks, all of them operator-facing or journaled: `DecisionPrompter.ask`
        # prints it, `gates.notify` announces it, the `decision-pending` journal
        # record carries it and `bmad-loop decisions --list` lists it. It reaches
        # `Bundle.decision_note` and `intent.md` too: `_agreeing_option` checks
        # option semantics, not the question, so this check closes that path.
        # Guarded on `is not None` so a non-string never also trips the emptiness
        # error — one error per fault.
        question = _plan_str(item, "question", decision_label, errors)
        if question is not None:
            question = question.strip()
            if not question:
                errors.append(f"{decision_label} has no question")
        options = []
        keys: set[str] = set()
        decision_bundle_names: set[str] = set()
        raw_options = _plan_list(item, "options", decision_label, errors)
        # Whether `keys` below is a faithful census of the options this decision
        # OFFERED. Only an object contributes a key, so a `null` container or a
        # dropped member leaves `keys` short and a perfectly good
        # `recommendation` would report `not an option` on top of the shape
        # error it is merely downstream of -- one fault, two errors, and a
        # re-driven triage session told to fix a field that was never wrong.
        # This is the `bundles`/`names` gap documented above, but not its
        # frequency: that one needs a second bundle to collide, while this one
        # fires on every shape-failed option a recommendation names.
        options_well_shaped = raw_options is not None
        for option_index, raw_option in enumerate(raw_options or []):
            raw = _plan_mapping(raw_option, f"{decision_label} options[{option_index}]", errors)
            if raw is None:
                options_well_shaped = False
                continue
            raw_key = raw.get("key", "")
            # Positional unless the key is a string, for the reason the `bundles`
            # loop is positional. `key` IS type-checked now (DW-156 — it is printed
            # among the options by `DecisionPrompter.ask` and `decisions --list`,
            # persisted into the answer store and written to the
            # `decision-answered` journal record), but the label still has to be
            # derived from the RAW value BEFORE that check runs: a failed check
            # leaves nothing to name the option with, and interpolating the raw
            # value would print an object key's own prose into a message this file
            # promises carries type names only — and these reach a journal. A
            # string key keeps today's wording byte for byte, empty ones included.
            where = (
                f"{decision_label} option {raw_key}"
                if isinstance(raw_key, str)
                else f"{decision_label} options[{option_index}]"
            )
            key = _plan_str(raw, "key", where, errors)
            if key is None:
                # `keys` is now short by one, exactly as a dropped member leaves
                # it short: a sound `recommendation` must not report `not an
                # option` on top of the fault it is merely downstream of.
                options_well_shaped = False
            # Every free-text scalar this option contributes downstream, screened
            # before any of them is read. A field that failed the type check is
            # None from here on, and each value check below is guarded on that --
            # one error per fault, never a type error plus the empty-value error
            # a "" fallback would also have tripped.
            effect = _plan_str(raw, "effect", where, errors)
            intent = _plan_str(raw, "intent", where, errors)
            if intent is not None:
                intent = intent.strip()
            option_label = _plan_str(raw, "label", where, errors)
            if option_label is not None:
                option_label = option_label.strip()
            resolution = _plan_str(raw, "resolution", where, errors)
            if resolution is not None:
                resolution = resolution.strip()
            bundle_name = _plan_str(raw, "bundle_name", where, errors)
            if key is not None:
                # The one site in this loop that still interpolates an identifier's
                # VALUE rather than a positional label. It is leak-free only because
                # `key` is `_plan_str`-screened above and so is known to be a string
                # here — not because the label is positional (DW-156 carries DW-157
                # at this site).
                if not key or key in keys:
                    errors.append(f"{decision_label}: missing/duplicate option key {key!r}")
                keys.add(key)
            if effect is not None and effect not in DECISION_EFFECTS:
                errors.append(f"{where}: bad effect {effect!r}")
            if effect == "build" and intent is not None and not intent:
                errors.append(f"{where}: effect 'build' needs intent")
            if bundle_name is not None:
                if bundle_name and not BUNDLE_NAME_RE.match(bundle_name):
                    errors.append(f"{where}: bad bundle_name {bundle_name!r}")
                # The second site that mints a bundle directory, gated for the reason
                # stated at the `bundles` loop above. A build-effect option's
                # `bundle_name` becomes `Bundle.name` in `_materialize_bundles`, so it
                # reaches `_write_intent`'s cycle-1 directory by the identical path --
                # `BUNDLE_NAME_RE` is no more able to express the rule here than there.
                # Guarded on the match above so one bad name yields one error, and on
                # nothing else: an absent `bundle_name` fails that match already.
                if BUNDLE_NAME_RE.match(bundle_name) and safe_segment(bundle_name) != bundle_name:
                    errors.append(
                        f"{where}: bundle_name {bundle_name!r} is not a legal path segment"
                    )
                if effect == "build" and bundle_name:
                    if bundle_name in names:
                        errors.append(f"duplicate bundle name {bundle_name!r}")
                    decision_bundle_names.add(bundle_name)
            options.append(
                DecisionOption(
                    key=key or "",
                    label=option_label or key or "",
                    effect=effect or "",
                    intent=intent or "",
                    resolution=resolution or "",
                    bundle_name=bundle_name or "",
                )
            )
        names.update(decision_bundle_names)
        # The RAW length, not the surviving one: a dropped member already
        # reported its own fault and must not also trip the arity error.
        if raw_options is not None and len(raw_options) < 2:
            errors.append(f"{decision_label} needs at least 2 options")
        recommendation = _plan_str(item, "recommendation", decision_label, errors)
        # Guarded on the option shapes for the reason stated at the loop above:
        # against a short `keys` this check reports a fault the plan does not
        # have. A recommendation that really is bogus is still refused on the
        # next pass, once the options are objects.
        if recommendation is not None and options_well_shaped and recommendation not in keys:
            errors.append(f"{decision_label}: recommendation {recommendation!r} not an option")
        context = _plan_str(item, "context", decision_label, errors)
        decisions.append(
            Decision(
                dw_id,
                question or "",
                (context or "").strip(),
                tuple(options),
                recommendation or "",
            )
        )

    unclaimed = sorted(universe - set(seen))
    if unclaimed:
        # Sorted on the IDENTITY as ever, joined on the DISPLAY name (DW-179).
        # `universe` is a subset of `shown_open`'s keys by construction — with
        # `expected_open_ids is None` universe IS `set(shown_open)`, and otherwise
        # the equality check above already returned on any mismatch — so the
        # direct index is total, the same invariant `invented` relies on.
        errors.append(f"open entries not triaged: {', '.join(shown_open[i] for i in unclaimed)}")

    if errors:
        return None, errors
    return (
        TriagePlan(
            open_ids=frozenset(universe),
            already_resolved=tuple(resolved),
            bundles=tuple(bundles),
            blocked=tuple(blocked),
            skip=tuple(skip),
            decisions=tuple(decisions),
        ),
        [],
    )


# ---------------------------------------------------------- migration plan


@dataclass(frozen=True)
class PreCanonical:
    """What a pre-existing canonical entry is held to across a migration.

    Status alone was the whole snapshot until #519, and that is what let a
    rewrite drop a ``gate:`` line and pass: the gate is the one field whose loss
    is both silent and unsafe. ``deferred-work-format.md`` calls removing it
    "the exact failure this field exists to prevent", and
    ``Engine._refuse_gated_story`` then dispatches the story the entry was
    holding back.

    ``gate_tokens`` unions :attr:`~bmad_loop.deferredwork.EntryGates.tokens`
    with ``malformed`` because the question is "did a token the entry declared
    survive", not "was it enforceable". A malformed ``gate: 3.2`` gates nothing,
    but it reads to anyone scanning the entry as a gate in force and ``validate``
    reports it (``deferred.hard-gate-unstructured``); dropping it retires that
    report silently, which is the same failure one level down.

    The counts ``EntryGates`` also carries — ``lines``, ``empty``, ``near_miss``
    — are deliberately NOT snapshotted. None of them names a story, so losing one
    cannot change which story is gated, and they are exactly what a legitimate
    reflow of a multi-line declaration moves.

    ``origins`` and ``source_specs`` are the appenders' dedupe keys
    (:func:`~bmad_loop.deferredwork.field_line_present` in ``_apply_append`` and
    the engine's defer paths). A rewrite that drops or edits one leaves the entry
    standing but unrecognisable to the next defer of the same work, which then
    appends a duplicate (DW-363). Defaulted to ``()`` — held to nothing — so a
    snapshot built without them keeps its old meaning.
    """

    status: str
    gate_tokens: tuple[str, ...]
    severity: str | None
    origins: tuple[str, ...] = ()
    source_specs: tuple[str, ...] = ()


def snapshot_canonical(text: str) -> dict[str, PreCanonical]:
    """The pre-migration state ``validate_migration`` holds the rewrite to.

    A named function rather than a comprehension inlined at its one call site so
    that the tests grade the snapshot production actually builds: a hand-written
    ``{"DW-1": PreCanonical("open", ("3-2",), "high")}`` would pass whatever the parser
    really produces for that entry, and the bug being fixed here lived in the
    snapshot, not in the comparison.

    Keying by id is safe only because ``_ensure_migration`` refuses a ledger
    that carries duplicate canonical ids before any rewrite is attempted. Do
    not soften that refusal into per-id collapse-hardening here: tokens and
    status snapshotted independently describe an entry that never existed, and
    each half patched on its own opens the next cross-product (a token
    harvested from a ``done`` twin paired with an ``open`` twin's status both
    refuses a faithful rewrite and newly gates a story that was not gated).
    """
    snapshot: dict[str, PreCanonical] = {}
    for e in deferredwork.parse_ledger(text):
        g = deferredwork.gates(e)
        snapshot[e.id] = PreCanonical(
            e.status,
            g.tokens + g.malformed,
            e.severity,
            deferredwork.field_values(e, "origin"),
            deferredwork.field_values(e, "source_spec"),
        )
    return snapshot


def duplicate_ids(entries: Iterable[deferredwork.DWEntry]) -> list[str]:
    """The DW ids naming more than one entry, sorted.

    One function for both sides of a migration on purpose: the rewrite is
    refused when the ledger it STARTED from carries duplicates and when the
    ledger it produced does, and two detectors that disagreed about what counts
    as a duplicate would leave exactly the gap between them open.
    """
    seen: set[str] = set()
    dupes: set[str] = set()
    for e in entries:
        (dupes if e.id in seen else seen).add(e.id)
    return sorted(dupes)


def validate_migration(
    rj: dict[str, Any] | None,
    manifest: list[dict[str, Any]],
    pre_canonical: dict[str, PreCanonical],
    new_text: str,
) -> list[str]:
    """Deterministic validation of a legacy-ledger migration session: the
    rewritten ledger must contain zero legacy items, preserve every
    pre-existing canonical entry's status, every ``gate:`` token and every
    ``origin:`` / ``source_spec:`` dedupe key it declared, continue DW
    numbering, and the result.json mapping must cover the manifest exactly. Returns errors, empty on success.
    """
    if rj is None:
        rj = {}
    if not isinstance(rj, dict):
        # The DW-155 guard `validate_triage` carries one function over, which this
        # twin was left without (DW-170): `rj = rj or {}` substituted only on a
        # FALSY document, so every other wrong-shape top level -- a list, a string,
        # a number -- reached `.get` and raised `AttributeError` out of THIS
        # function. When DW-170 wrote this guard it bought totality for this
        # function's own callers only, NOT a live crash fix: `_ensure_migration`,
        # the only production caller, could not deliver a non-dict here, because
        # `Engine._run_session` dereferenced `result.result_json.get(...)` behind
        # an `is not None` check alone -- a truthy non-dict raised THERE, inside
        # `_run_session`, before this guard was reached. DW-206 routed that frame
        # through `model.result_mapping` while leaving the document itself
        # untouched, so the migration lane now runs to this guard and it answers
        # a real shape rather than an unreachable one -- the same reachability
        # the `validate_triage` twin gained. Refused through the existing
        # `errors` channel; never raised, never repaired.
        return [f"migration result not a JSON object: {type(rj).__name__}"]
    if rj.get("workflow") != MIGRATE_WORKFLOW:
        return [f"workflow must be {MIGRATE_WORKFLOW!r}: got {_shown_value(rj.get('workflow'))}"]
    errors: list[str] = []

    leftovers = deferredwork.parse_legacy(new_text)
    if leftovers:
        listed = "; ".join(f"{e.section or 'top level'}: {e.title[:60]}" for e in leftovers[:10])
        errors.append(f"{len(leftovers)} legacy item(s) still parse as legacy: {listed}")

    parsed = deferredwork.parse_ledger(new_text)
    entries: dict[str, deferredwork.DWEntry] = {e.id: e for e in parsed}
    dupes = duplicate_ids(parsed)
    if dupes:
        errors.append("duplicate DW ids: " + ", ".join(dupes))

    def first_word(status: str) -> str:
        return status.split()[0] if status.split() else ""

    pre_max = max(
        (dw_id.removeprefix("DW-") for dw_id in pre_canonical),
        key=decimal_digits_key,
        default="0",
    )
    pre_max = decimal_digits_key(pre_max)[1]
    for dw_id, pre in pre_canonical.items():
        e = entries.get(dw_id)
        if e is None:
            errors.append(f"pre-existing {dw_id} disappeared")
            continue
        if first_word(e.status) != first_word(pre.status):
            errors.append(f"pre-existing {dw_id} status changed: {pre.status!r} -> {e.status!r}")
        if e.severity != pre.severity:
            errors.append(
                f"pre-existing {dw_id} severity changed: {pre.severity!r} -> {e.severity!r}"
            )
        # Drops and edits only; an ADDED token is deliberately accepted. The two
        # directions are not the same failure: a dropped token un-gates a story
        # silently, which is what #519 is about, while an added one over-blocks
        # loudly and in the safe direction — the operator meets a refusal naming
        # the entry. Refusing an addition would spend one of the two migration
        # attempts on the only direction that cannot cause the failure this
        # guard exists to stop. An EDITED token is caught here anyway: an edit
        # is a drop plus an add, and the drop half is what this reads.
        post = deferredwork.gates(e)
        kept = set(post.tokens) | set(post.malformed)
        lost = [t for t in pre.gate_tokens if t not in kept]
        if lost:
            errors.append(f"pre-existing {dw_id} lost gate token(s): {', '.join(lost)}")
        # The dedupe keys, bounded the same way and for a matching reason: a
        # dropped or edited key lets the next defer of this work append a
        # duplicate (DW-363), while an added line only widens what the entry
        # already answers for.
        for field, held in (("origin", pre.origins), ("source_spec", pre.source_specs)):
            now = set(deferredwork.field_values(e, field))
            gone = [v for v in held if v not in now]
            if gone:
                errors.append(
                    f"pre-existing {dw_id} lost {field} value(s): "
                    + ", ".join(repr(v) for v in gone)
                )
    for dw_id, e in entries.items():
        if dw_id in pre_canonical:
            continue
        if decimal_digits_key(dw_id.removeprefix("DW-")) <= decimal_digits_key(pre_max):
            errors.append(f"new entry {dw_id} does not continue numbering past DW-{pre_max}")
        if first_word(e.status) not in ("open", "done"):
            errors.append(f"new entry {dw_id} has status {e.status!r}; want open or done")

    manifest_by_key = {str(m["key"]): m for m in manifest}
    mapping = rj.get("mapping", [])
    if not isinstance(mapping, list):
        return errors + ["mapping must be a list of {key, dw_id}"]
    seen_keys: set[str] = set()
    target_by_key: dict[str, str] = {}
    sources_by_target: dict[str, list[dict[str, Any]]] = {}
    # Enumerated for the POSITION only: `key` and `dw_id` keep their `str(...)`
    # identities, so what maps, what is refused and what `seen_keys` records are
    # unchanged (DW-180). Screened is what gets PRINTED, because these errors
    # reach the migrate-decision journal record. The two display shapes split by
    # the wording each message already had: `invents unknown key` / `repeats key`
    # print the key `repr`-quoted, which `_shown_value` reproduces for a string,
    # while `no such entry` prints the id bare, which is `_plan_identifier`'s
    # `shown`. Both collapse to today's bytes for a STRING value and only for one:
    # the key half was `repr(str(raw))`, so a non-string SCALAR key that printed
    # `'5'` now prints `5` unquoted (see `_plan_identifier` for why that trade is
    # taken). Two messages here need no positional treatment at all, for the same
    # reachability reason: `repeats key` is past the `source is None` `continue`
    # and `manifest_by_key`'s keys are `str()`-forced, so its key is provably a
    # genuine manifest key — it is converted for UNIFORMITY with its sibling, not
    # from need — and `manifest says ..., ledger disagrees` is left alone outright
    # because `source` AND `target` are both non-`None` by the time it is
    # reachable, so its key and its id are both provably genuine.
    # `_plan_mapping` screens each member FIRST, as every `validate_triage` loop
    # does — a port of the DW-155/DW-158 guard, not a new policy. Without it
    # `item.get("key", "") if isinstance(item, dict) else ""` handed a `null` or
    # bare-string member to `manifest_by_key.get("")`, printing a shape fault as
    # `mapping invents unknown key ''` (DW-190). The trailing `manifest keys not
    # mapped:` error a drop provokes is the one the fall-through already
    # produced: only the first string of that two-element list changes.
    for item_index, item in enumerate(mapping):
        entry = _plan_mapping(item, f"mapping[{item_index}]", errors)
        if entry is None:
            continue
        raw_key = entry.get("key", "")
        raw_dw_id = entry.get("dw_id", "")
        key = str(raw_key)
        shown_key = _shown_value(raw_key)
        dw_id, shown_dw_id, _dw_id_label = _plan_identifier(
            raw_dw_id, f"mapping[{item_index}].dw_id", ""
        )
        source = manifest_by_key.get(key)
        if source is None:
            errors.append(f"mapping invents unknown key {shown_key}")
            continue
        if key in seen_keys:
            errors.append(f"mapping repeats key {shown_key}")
        seen_keys.add(key)
        target = entries.get(dw_id)
        if target is None:
            errors.append(f"mapping {key} -> {shown_dw_id}: no such entry in the ledger")
            continue
        # Recorded for the manifest-order pass below only once the id resolved
        # to a ledger entry: past this point `dw_id` is a key of `entries`, so
        # the bare `{target}` that pass prints is provably genuine (the same
        # reasoning `manifest says ..., ledger disagrees` relies on), and an id
        # `no such entry` already refused is not reported a second time as an
        # ordering fault.
        target_by_key.setdefault(key, dw_id)
        if dw_id in pre_canonical:
            errors.append(
                f"mapping {key} -> {dw_id}: legacy items must map to newly created entries"
            )
        else:
            sources_by_target.setdefault(dw_id, []).append(source)
            if (first_word(target.status) == "done") != bool(source["done"]):
                want = "done" if source["done"] else "open"
                errors.append(f"mapping {key} -> {dw_id}: manifest says {want}, ledger disagrees")
    for dw_id, sources in sources_by_target.items():
        target = entries[dw_id]
        source_severities = [source.get("severity") for source in sources]
        present = [severity for severity in source_severities if severity is not None]
        expected = max(present, key=SEVERITY_ORDER.__getitem__) if present else None
        if target.severity != expected:
            if len(sources) == 1:
                key = str(sources[0]["key"])
                errors.append(
                    f"mapping {key} -> {dw_id}: manifest severity "
                    f"{expected!r}, ledger has {target.severity!r}"
                )
            else:
                errors.append(
                    f"merged mapping -> {dw_id}: highest manifest severity "
                    f"{expected!r}, ledger has {target.severity!r}"
                )
    missing = sorted(set(manifest_by_key) - seen_keys)
    if missing:
        errors.append("manifest keys not mapped: " + ", ".join(missing))

    # Dry-run projects legacy ids in manifest/file order.  Hold the rewrite to
    # that same contiguous allocation so a selected provisional id cannot name
    # a different issue after migration.  Equal adjacent targets are the one
    # permitted exception: migration mode may merge duplicate legacy items,
    # including nonadjacent items, onto any target allocated earlier.
    expected_suffix = increment_decimal_digits(pre_max)
    allocated_targets: set[str] = set()
    for manifest_item in manifest:
        key = str(manifest_item["key"])
        target = target_by_key.get(key)
        if target is None:
            continue
        if target in allocated_targets:
            continue
        expected_target = f"DW-{expected_suffix}"
        if target != expected_target:
            errors.append(
                f"mapping {key} -> {target}: migration ids must follow manifest order; "
                f"expected {expected_target}"
            )
        allocated_targets.add(target)
        expected_suffix = increment_decimal_digits(expected_suffix)
    return errors


# --------------------------------------------------------------- prompting


class DecisionPrompter:
    """Walks the human through pending decisions on the terminal. Injection
    points exist so tests can script answers.

    The interactive terminal prompt is the v1 protocol: observers (the TUI
    dashboard, ATTENTION watchers) learn a sweep is blocked from the
    decision-pending journal event written just before ask() and attach to
    the sweep's tmux window to answer. A decisions-file protocol — engine
    writes the pending question to a file and polls for an answer the TUI
    could write in-app — is deliberately deferred to v2; it needs timeout +
    ownership semantics this run-blocking prompt avoids."""

    def __init__(
        self,
        input_fn: Callable[[str], str] = input,
        print_fn: Callable[[str], None] = print,
    ):
        self.input_fn = input_fn
        self.print_fn = print_fn

    def ask(self, decision: Decision) -> DecisionOption:
        p = self.print_fn
        p("")
        p(f"── decision needed: {decision.id} " + "─" * 30)
        p(decision.question)
        if decision.context:
            p("")
            p(decision.context)
        p("")
        for opt in decision.options:
            marker = "  (recommended)" if opt.key == decision.recommendation else ""
            p(f"  [{opt.key}] {opt.label} — {opt.effect}{marker}")
            if opt.intent:
                p(f"      {opt.intent}")
        keys = [o.key for o in decision.options]
        while True:
            raw = self.input_fn(
                f"choice [{'/'.join(keys)}] (enter = {decision.recommendation}): "
            ).strip()
            if not raw:
                raw = decision.recommendation
            chosen = decision.option(raw)
            if chosen is not None:
                return chosen
            p(f"  invalid choice {raw!r}")


# ------------------------------------------------------------ sweep engine


def _rearm_generation(task: StoryTask) -> None:
    """Open a new session-id generation for a sweep task restarting from ESCALATED.

    The restart resets ``attempt`` to 0 for a fresh budget, and that reset is exactly
    what makes the next dispatch re-mint ``attempt == 1`` — an id byte-equal to the
    abandoned attempt's, since ``engine._session_task_id`` emits its discriminator only
    above zero. The artifact a shared id corrupts is ``tasks/<id>/escalation.json``: the
    sweep skill writes it, and two records carrying one id both name that one mutable
    file, so the abandoned cycle's escalation is the fresh session's too.
    ``resolve._gather_escalations`` now opens each distinct ``task_id`` once and
    de-duplicates entries by content, so it no longer reports the same aliased file
    twice. Both adapters also unlink cycle outputs in ``start_session``, which stops a
    healthy restart from inheriting stale contents — but cleanup still leaves the two
    historical records naming one mutable directory: a healthy restart erases the
    abandoned cycle's artifact, while a re-escalation replaces it for both records.
    Minting a fresh id is what preserves one artifact namespace per recorded cycle.

    Same pattern as ``runs.rearm_escalation``, DIFFERENT reason: #705's harm is
    ``_resumable_session`` verdict replay, which runs only on the dev/review phases and
    never reaches ``TRIAGE_RUNNING``/``TRIAGE_VERIFY``. ``cmd_resolve`` *can* reach a
    sweep task (``_escalate`` raises with ``PAUSE_ESCALATION`` and a story key, which
    the engine persists), and its own bump there is harmless: the re-arm leaves the task
    PENDING, so this restart arm does not fire on top of it.

    Call ONLY where the task is taking a genuinely fresh attempt budget: the
    ``Phase.ESCALATED`` restart arms, and ``Sweep._reset_superseded_bundle_state``
    (a reset bundle task adopting a DIFFERENT bundle's ids never attempted that
    bundle at all). An ordinary non-escalated restart keeps its attempt counter, so
    ``attempt += 1`` already yields a fresh id; bumping there would move the
    namespace for nothing and break the "every id already on disk stays
    byte-identical" property the suffix rule exists to hold.
    """
    task.generation += 1


# The launch overrides a sweep run resolves against `[sweep]` policy. `sweep.json`
# persists each as nullable (None = "not given"); `SweepEngine.__init__` and
# `bmad-loop status` both resolve through `resolve_sweep_override`.
SWEEP_OVERRIDE_KEYS = ("max_bundles", "repeat", "max_cycles")

_T = TypeVar("_T")


def resolve_sweep_override(override: _T | None, policy_value: _T) -> _T:
    """The value a sweep run enforces for one of `SWEEP_OVERRIDE_KEYS`: its own
    override when one was given, else the policy's. Tested with `is not None`,
    never truthiness — an explicit `repeat=False` or `max_bundles=0` is an
    override, not an absence."""
    return override if override is not None else policy_value


# Bound on any artifact-derived text a session-failure diagnostic carries (#752):
# the journal records an error summary, never the document itself.
_DIAGNOSTIC_TEXT_LIMIT = 400


def _bounded(text: str, limit: int = _DIAGNOSTIC_TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _triage_verdict(doc: dict[str, Any], open_now: set[str] | None) -> list[str]:
    """`validate_triage`'s errors for ``doc`` as the completed path would grade it —
    bundle names normalized first — on a private copy, so a diagnostic read never
    repairs the artifact it inspects."""
    graded = copy.deepcopy(doc)
    _normalize_bundle_names(graded)
    return validate_triage(graded, open_now)[1]


def _hook_verdict(kinds: set[str]) -> str:
    if not kinds:
        return "none"
    if "Stop" in kinds:
        return "stop"
    if "SessionStart" in kinds:
        return "session-start-without-stop"
    return "no-session-start-or-stop"


def _ledger_digest(text: str | None) -> str:
    """The DW-646 uncharged-pause latch value for one ledger read: ``"absent"``
    for a deleted ledger (distinct from an emptied one), else ``"sha256:<hex>"``
    of its UTF-8 bytes."""
    if text is None:
        return "absent"
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _diagnostic_suffix(diagnostic: dict[str, Any] | None) -> str:
    """The escalation-text tail for a non-completed session's diagnostic (#752):
    what was on disk and which hook events arrived, so an operator whose event
    channel is miswired debugs the channel, not the agent's output. Nested-CLI
    events attribution dropped are named too: ``foreign ignored`` counts foreign
    ids (#767), ``foreign id-less events ignored`` the id-less events lineage dropped (DW-507).
    A ``hint`` naming the likely cause closes the tail."""
    if diagnostic is None:
        return ""
    artifact = str(diagnostic["artifact"])
    if diagnostic.get("artifact_error"):
        artifact += f" ({diagnostic['artifact_error']})"
    hooks = str(diagnostic["hook_events"])
    if diagnostic.get("hook_foreign_ids"):
        hooks += f"; foreign ignored: {diagnostic['hook_foreign_ids']}"
    if diagnostic.get("hook_foreign_idless"):
        hooks += f"; foreign id-less events ignored: {diagnostic['hook_foreign_idless']}"
    if diagnostic.get("hint"):
        hooks += f"; hint: {diagnostic['hint']}"
    return f" [result.json: {artifact}; hook events: {hooks}]"


_VALIDATION_CAP_PREFIX = {
    "triage": "triage output failed validation: ",
    "migration": "migration failed deterministic validation: ",
}


def _cap_reason(
    leg: str,
    result: SessionResult,
    errors: list[str],
    task: StoryTask,
    diagnostic: dict[str, Any] | None,
) -> str:
    """The attempt-cap escalation reason of the triage or migration leg (#752).

    A completed session's output was validated and rejected, so the cap blames
    the output. A non-completed session's output was never validated (a
    timeout's result.json is not read as a completion), so blaming it sends the
    operator hunting for an output defect that is not there: the cap reads
    ``session failed:`` instead, which ``pause_title`` titles as a non-CRITICAL
    pause."""
    if result.status != "completed":
        prefix = "session failed: "
        tail = f" after {task.attempt} attempt(s)"
    else:
        prefix = _VALIDATION_CAP_PREFIX[leg]
        tail = ""
    return prefix + "; ".join(errors) + tail + _diagnostic_suffix(diagnostic)


class NoBoardWorkSource:
    """The work source of a sweep on a BMAD v7 project: an empty queue with no
    board behind it.

    A sweep never picks from its work source: its own ``_loop`` reads the
    deferred-work ledger. The source only answers the Engine code a sweep
    inherits. The base engine's sprint source reads ``sprint-status.yaml`` and
    has epics, and a v7 project has neither. This one reads nothing: the queue
    is empty and there are no epics, so the epic and retrospective methods give
    the same inert answers as a stories run's. ``name`` is the run's persisted
    source, which a sweep never sets."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def has_epics(self) -> bool:
        return False

    def pick(self, phases: Any, current_epic: int | None) -> Pick:
        del phases, current_epic
        return Pick()

    def remaining_estimate(self, phases: Any) -> int:
        del phases
        return 0

    def epic_progress(self, epic: int) -> EpicProgress:
        del epic
        return EpicProgress(complete=False, retro_done=False)

    def retro_done(self, epic: int) -> bool:
        del epic
        return False

    def retro_artifact_errors(self, epic: int) -> tuple[list[str], list[Path]]:
        del epic
        return ["a v7 sweep has no epic retrospective"], []

    def retro_docs(self, epic: int) -> list[Path]:
        del epic
        return []

    def retro_commit_paths(self, docs: Iterable[Path]) -> set[Path]:
        return set(docs)

    def retro_target(self, epic: int) -> str:
        return str(epic)

    def epic_label(self, epic: int) -> str:
        return f"epic-{epic}"


if TYPE_CHECKING:
    _conforms: type[WorkSource] = NoBoardWorkSource


class SweepEngine(CoordinatorFlowMixin, Engine):
    """Engine variant whose loop processes the deferred-work ledger instead
    of sprint-status. Bundles reuse the inherited story pipeline through the
    override seams; the triage session has its own phase pair.

    A v7 sweep under ``[scm] max_parallel > 1`` fans a cycle's bundles out to
    worker runs through the coordinator (:class:`CoordinatorFlowMixin`,
    `_coordinate_bundles`): admission honors ``after`` and the lane lands
    bundles in dispatch order. When the code repository tracks the ledger (T1)
    a worker leaves it out of its unit commit, and the lane carries each landed
    bundle's close and harvest onto the target. Every other sweep runs its
    bundles one after another."""

    def __init__(
        self,
        *args: Any,
        triage_adapter: Any = None,
        prompting: bool = False,
        decisions_only: bool = False,
        max_bundles: int | None = None,
        repeat: bool | None = None,
        max_cycles: int | None = None,
        only_ids: tuple[str, ...] | None = None,
        min_severity: str | None = None,
        prompter: DecisionPrompter | None = None,
        worker_spawner: WorkerSpawner | None = None,
        coordinator_sleep: Callable[[float], None] = time.sleep,
        digest_probe: Callable[[], str] | None = None,
        grants_probe: Callable[[], str] | None = None,
        **kwargs: Any,
    ):
        # v7: a ticket store no checkout carries is shared, as in a tickets run
        # (`TicketsEngine.__init__`) — the ledger and bundle plans under it stay at
        # the main checkout and worktree mounts are redirected to it. Read from the
        # topology the sweep recorded at its start (`runsetup.compose_sweep`), moved
        # with a renamed project.
        state, paths = kwargs.get("state"), kwargs.get("paths")
        if state is not None and paths is not None and state.store_topology:
            kwargs["paths"] = ticketstore.with_shared_store(
                paths, live_store_topology(state, paths.project)
            )
        # Whether `store-unversioned` is already journaled for this run (None until
        # the journal is first read for it, `_note_store_unversioned`).
        self._unversioned_noted: bool | None = None
        super().__init__(*args, **kwargs)
        self.adapters["triage"] = (
            triage_adapter if triage_adapter is not None else self.adapters["dev"]
        )
        # `Engine.__init__` attached the journal to the adapters it knew about; a
        # distinct triage adapter arrives after that, so attach it here too or every
        # sweep triage session would emit no `session-idle`/`session-active` (#680).
        self.adapters["triage"].journal = self.journal
        # A synthesizing adapter scans its own `paths` for a bundle's first-attempt
        # plan (`_artifact_dirs`), and `make_adapters` loads them without the shared
        # store, so under worktree isolation it would look in the unit checkout
        # while the redirected mount writes the plan to the main checkout's store.
        # Hand it the store too. A tickets run pins its plan from attempt 1 and
        # never scans.
        if self.paths.shared_store is not None:
            for owned in self.adapters.values():
                held = getattr(owned, "paths", None)
                if isinstance(held, ProjectPaths) and held.shared_store is None:
                    setattr(owned, "paths", replace(held, shared_store=self.paths.shared_store))
        self.prompting = prompting
        self.decisions_only = decisions_only
        self.max_bundles = resolve_sweep_override(max_bundles, self.policy.sweep.max_bundles)
        self.repeat = resolve_sweep_override(repeat, self.policy.sweep.repeat)
        self.max_cycles = resolve_sweep_override(max_cycles, self.policy.sweep.max_cycles)
        self.only_ids = only_ids
        self.min_severity = min_severity
        self._selection_started = self.state.sweep_cycle > 1 or any(
            key == TRIAGE_KEY or key.startswith(f"{TRIAGE_KEY}-") or BUNDLE_KEY_RE.match(key)
            for key in self.state.tasks
        )
        self.prompter = prompter or DecisionPrompter()
        # A worker run's bound bundle (`_bind_worker_unit`): its ids and the intent
        # document copied into this run dir. None until bound.
        self._worker_bundle: tuple[list[str], str] | None = None
        # The two decision quarantines — ids already journaled as skipped, and
        # ids whose recorded answer was already journaled as DROPPED (and
        # notified) — live on `state` (`sweep_skipped_decisions` /
        # `sweep_dropped_decisions`), not here. Since DW-200 a THIRD sweep list
        # rides beside them, `sweep_unlanded_decisions`, and it is not a
        # quarantine: it records a VERDICT (`record_decision` wrote no line for
        # this `build` answer) rather than an announcement. It is persisted for
        # the same reason these two are — the observation and its consumer sit in
        # different phases, so an interruption between them must not lose it —
        # and for no other. Its bound is narrower than a quarantine's, and stated
        # exactly: a drop that ANNOUNCES an id clears that id, and nothing else
        # does. An id whose decision a later cycle's fresh triage no longer
        # raises, or one already in `sweep_dropped_decisions` when the lane is
        # re-entered, therefore stays on the list for the life of the run. That
        # is harmless rather than a leak — the list is only ever read at the
        # build lane, which is never reached for an id this cycle's plan does not
        # raise — so no clearing sweep is worth the second write path it would
        # add.
        #
        # Without the two quarantines a persistent decision item notifies once
        # per repeat cycle, and a cycle whose re-triage happens to mint an
        # AGREEING option revives a decision the operator was already told had
        # been dropped: `_materialize_bundles` leaves the run-level `answers`
        # entry alone (it is the human's recorded answer and stays auditable on
        # disk), so `_decisions_phase` re-reads it every cycle. They are
        # persisted run state (DW-124), deliberately:
        # the disposition is the RUN's — so a pause/resume of the same run must
        # not re-announce it, while a NEW run re-evaluates from scratch — and
        # the answer is the human's.
        #
        # The undecodable-prune carry (DW-182/186) is the exact opposite call, and
        # the contrast is the argument for both. It lives HERE, on the instance,
        # never on `state`: its only consumer is the `_loop` frame that just called
        # `_cycle`, and it has to reach that frame because the repeat boundary
        # below it COMMITS the ledger — a refusal that stays inside the prune
        # publishes bytes nobody could decode and crashes cycle N+1 on them
        # anyway. Persisting it would encode a decision no resume can reach:
        # `_loop`'s own read of the identical bytes ends the run at the top of the
        # cycle body (it degrades through `_read_cycle_ledger` since DW-197, where
        # it used to raise — the conclusion is the same either way), so a resume of
        # this run never gets far enough to read the flag. The quarantines above are
        # persisted because their disposition outlives the frame that made it; this
        # one cannot outlive it at all. That argument is about UNDECODABLE bytes
        # and holds only for them; see `_record_ledger_doubt` for the class it does
        # not cover, where the doubt IS persisted for the resume this one says
        # cannot happen. The two rationales do not contradict each other.
        self._prune_ledger_unreadable = False
        # DW-197's sibling latch, carrying the prune's OS-fault refusal to `_loop`
        # for exactly the reasons the one above carries the undecodable one. A
        # SECOND flag rather than a widened `_prune_ledger_unreadable`, on two
        # counts: the two stops report DIFFERENT closed tokens (`ledger-unreadable`
        # is "bytes nobody could decode", `ledger-inaccessible` is "the OS refused
        # the read", and `reason`/`error` are both dropped from diagnose dumps, so
        # the token is the only thing that survives one), and
        # `test_every_repeat_stop_pairs_its_reason_with_the_same_stop_cause` parses
        # this module and requires a LITERAL `reason=`/`stop_cause=` pair at every
        # `sweep-repeat-done` write — one write carrying a variable token would gut
        # that guard. Instance state, never `state`, for the identical reason.
        self._prune_ledger_inaccessible = False
        # This cycle's decision-effect verdict. Instance state lets `_cycle` and
        # `_loop` share the latch without changing the decision-phase return tuple.
        # Unlike the prune latch, this also covers faults on decodable bytes.
        self._ledger_in_doubt = False
        # DW-216. `_close_resolved`'s half of the same verdict, on a latch of its
        # OWN rather than folded into the one above. The reason is the publish
        # spelling at the bottom of `_decisions_phase`: it assigns
        # `self._ledger_in_doubt = ledger_in_doubt` with `=`, not `|=`, and
        # deliberately — a healthy decision phase must CLEAR a doubt an earlier
        # cycle raised, or one bad cycle would withhold every bundle for the rest
        # of the run. `_close_resolved` runs AHEAD of that assign in the same
        # cycle, so an OR at the arming site would simply be overwritten by a
        # healthy phase and the close-phase fault would vanish. Cycle-scoped like
        # the verdict it joins: reset at the top of `_close_resolved`, which runs
        # once per cycle and first. Read only through `_ledger_unfit_to_publish`.
        self._close_ledger_in_doubt = False
        # DW-218/219. Whether the run-scoped mirror was already True in the
        # `state.json` this engine was built from — i.e. whether some PREVIOUS
        # process formed the verdict. Read once, here, because `_release_ledger_doubt`
        # has to tell an arm THIS walk made (which a later landed effect legitimately
        # disproves) from one it merely inherited (which nothing this process observes
        # can speak to). Sampled before any phase runs, so no arm of this run's own
        # can contaminate it.
        self._ledger_doubt_inherited = self.state.sweep_ledger_in_doubt
        self.state.run_type = "sweep"
        self._init_coordinator(
            worker_spawner=worker_spawner,
            coordinator_sleep=coordinator_sleep,
            digest_probe=digest_probe,
            grants_probe=grants_probe,
        )
        # One coordinated cycle's admission state (`_coordinate_bundles`): the
        # bundles not yet admitted, in plan order; each plan name's resolved
        # (name, attempt); the keys `_cycle` grades; the plan names skipped,
        # withheld or unnamed this cycle (an `after` naming one is unmet); the plan
        # names that landed before this cycle's bundles were materialized
        # (`_bundles_landed_earlier`: an `after` naming one is met); and the
        # prepared task each dispatch registers (`_dispatch_placeholder`).
        self._bundle_cycle = 0
        self._bundle_queue: deque[Bundle] = deque()
        self._bundle_names: dict[str, tuple[str, int]] = {}
        self._bundle_landed_earlier: frozenset[str] = frozenset()
        self._bundle_graded: list[str] = []
        self._bundle_skipped: set[str] = set()
        self._bundle_prepared: dict[str, StoryTask] = {}
        self._coordinator_unavailable_noted = False
        # Set while `_coordinate_with_barrier` runs the coordinator: a ledger store
        # commit (T3/T4) a bundle's close, defer or harvest carry owes is latched
        # (`sweep_ledger_store_publish_owed`) for the zero-in-flight barrier rather
        # than committed while another worker's early close sits in the ledger.
        self._ledger_publish_at_barrier = False
        # Set while `_settle_deferred_head` runs, so its harvest carry leaves the
        # ledger to the deferred publisher that follows it.
        self._settling_deferred_head = False

    def _ledger_unfit_to_publish(self) -> bool:
        """This cycle's verdict from BOTH phases that can raise it (DW-216/217/220),
        OR the RUN's persisted one (DW-218/219).

        The dispatch gate in `_cycle`, `_loop`'s shared stop arm,
        `_prune_pre_answers`' refusal, `_decisions_phase`'s tail publish, and every
        ledger PUBLISHER a resume can reach ahead of that gate — `_close_resolved`'s
        two commit arms, `_loop`'s in-flight recovery pass and the publish that
        follows it (the debt settle included), `_loop`'s legacy-migration arm,
        `_publish_stranded_close` (DW-250: the whole publisher, above both of its
        probes), and the retro action-item ingest (DW-388: `_loop`'s call gate
        and its own publish) — and `_loop`'s no-open repair notice (DW-251) all read the doubt
        through here, so a future arming site cannot be wired into one reader and
        missed by the others — which is precisely how the close phase's fault
        reached `_write_intent`'s bare `read_for_write` while the gate above it saw
        a False latch. The persisted term is added HERE for the same reason: one
        reader, however many consumers, no second spelling to keep in step. The
        list above is not a count to keep exact; the invariant is that nothing
        reads `state.sweep_ledger_in_doubt`, `_ledger_in_doubt` or
        `_close_ledger_in_doubt` except through this method.

        The persisted term is safe beside the two cycle-scoped ones. `_loop` stops
        (repeat) or returns (non-repeat, `--decisions-only`) when doubt remains
        armed at the cycle boundary, so no later cycle inherits that doubt inside
        this process. `_release_ledger_doubt` clears the mirror when a later effect
        lands, but only for an arm THIS process made and while the close phase's
        latch is clear. A cycle that releases its doubt can continue repeating.
        Across a RESUME, the inherited mirror preserves a verdict the instance
        latches lost — the defect it exists for.
        """
        return (
            self.state.sweep_ledger_in_doubt or self._ledger_in_doubt or self._close_ledger_in_doubt
        )

    def _quarantine(self, ids: list[str], dw_id: str) -> None:
        """Add `dw_id` to one of `state`'s decision quarantines if absent, and
        persist immediately — mirroring `Engine._run_auto_sweep`'s
        mutate-then-`_save()` latch, since the whole point of the list is that a
        resume of this run sees it.

        Every ANNOUNCING call site runs this AFTER its journal row and its notify,
        so the residual crash window (announced, not yet persisted) resumes into a
        re-announcement rather than into a silent quarantine — the safe
        direction for a record an operator reads.

        `sweep_unlanded_decisions` (DW-200) is the one list this writes that
        announces nothing: it records a VERDICT the moment `record_decision`
        reports no `decision:` line, ahead of the drop that later announces it, so
        the ordering rule above has no notify to be after. The same
        mutate-then-`_save()` latch is what the verdict needs, which is why it
        goes through this helper rather than an inline append."""
        if dw_id not in ids:
            ids.append(dw_id)
        self._save()

    def _record_ledger_doubt(self) -> None:
        """Mirror a cycle's ledger-publication doubt onto RUN state (DW-218/219).

        The same mutate-then-`_save()` latch `_quarantine` takes, and taken at
        EVERY ARMING SITE rather than at `_cycle`'s dispatch gate or at
        `_decisions_phase`'s tail publish: the window that loses the verdict opens
        the instant a latch is armed and closes only when the gate has reported.
        DW-219's trigger is the `_check_stop_request()` the withheld branch takes
        AHEAD of its `sweep-bundles-withheld` row; DW-218's is any crash in the
        same span. A write at the gate would leave both open, and a write at the
        tail publish alone leaves the LONGEST span of all open: the walk's own
        interactive arm arms and then `continue`s into an iteration that blocks on
        `prompter.ask`, so a stop or crash at a LATER decision's prompt ends the
        process with the verdict still only in memory.

        Arming in-walk does not make the run-scoped flag stickier than the latch it
        mirrors — outside the two states `_release_ledger_doubt` refuses to clear,
        where it is stickier on purpose (see that helper's guard paragraphs).
        `_decisions_phase`'s commit gate and `_cycle`'s dispatch gate both read the
        mirror through `_ledger_unfit_to_publish()`, so a mirror that outlived a
        doubt the walk went on to disprove would withhold a commit and a dispatch
        that the local latch had already released. `_release_ledger_doubt` is the
        counterpart, called from the two sites that clear the local latch — and it
        clears only for an arm THIS process made, refusing while the close phase's
        latch is armed this cycle or while the mirror was inherited from a previous
        process.

        DW-218's own stated repro — `_prune_pre_answers` letting an `OSError`
        propagate out of the cycle — is no longer reachable, and the entry is kept
        for its CLASS rather than that path: DW-197 degrades that read to a latch
        and a journal row, and DW-217's `ledger-in-doubt` refusal returns ahead of
        the store write. A reader chasing the entry's repro would be hunting a path
        that no longer exists; the crash window this closes is the general one.

        Why this verdict is persisted where `_prune_ledger_unreadable` is not, so
        the two rationales cannot be read as contradicting each other. The prune
        latch is unpersisted because a resume of the same run meets the identical
        bytes at `_loop`'s own top-of-cycle read and ends the run there, so no
        resume can get far enough to read a persisted flag. That argument holds
        only for bytes NOBODY CAN DECODE. This verdict also arms on `OSError` /
        `ValueError` / `StateRootError` and on a write that half-landed — none of
        which say the bytes fail to decode. On that class the resume's re-read
        PASSES, `pending` filters the stored answer out (it is already in
        `answers`), the DW-167 re-apply walk drops the id because the half-write
        already flipped it to `done`, and `_decisions_phase` re-assigns `False`. So
        the resumed cycle sails past every in-memory arm and dispatches — the exact
        resume the prune argument says cannot happen.

        Only on the False->True EDGE, so the nine call sites (the close phase's
        degrade, the five arms inside the decision phase, that phase's tail
        publish, `_commit_ledger`'s ledger-family refusal arm since DW-244, and
        its ledger-family resolve-fault arm since DW-260) cost one `_save()`
        per edge rather than one per arm — an edge, not a run: `_release_ledger_doubt`
        writing False re-opens it, so a fault/success/fault sequence inside one walk
        saves here more than once. That helper owns the lifetime from here: it clears
        the mirror for an arm THIS process made, while an arm inherited across a
        resume or raised by the close phase stays until a human edits the ledger and
        starts a fresh `bmad-loop sweep`, which is a new run with fresh state.
        """
        if not self.state.sweep_ledger_in_doubt:
            self.state.sweep_ledger_in_doubt = True
            self._save()

    def _release_ledger_doubt(self) -> None:
        """The counterpart to `_record_ledger_doubt`, and the reason arming at the
        in-walk sites does not make the mirror STICKIER than the latch it mirrors —
        outside the two states the guards below refuse to clear, where it is
        stickier deliberately.

        `_decisions_phase`'s local `ledger_in_doubt` is the LAST attempt's verdict,
        not the walk's: an effect that lands afterwards proves the ledger reads and
        writes again, so the walk clears it and the cycle dispatches. Mirroring at
        the arm without mirroring that clear would make the run-scoped flag sticky
        in a way the latch never was — the withheld dispatch
        `test_an_effect_landing_after_the_reapply_gate_refusal_clears_the_doubt`
        ablates against by name. So this is called from exactly the two sites that
        clear the local latch, on exactly the proof those sites rest on.

        It does not reopen DW-218/219's window: the crash class those entries name
        is a process that dies BETWEEN an arm and the next successful land, and
        across that span the mirror is on disk. What clears is a doubt the walk
        itself went on to disprove.

        Guarded on `_close_ledger_in_doubt` because that latch is a DIFFERENT
        phase's verdict about a DIFFERENT write (DW-216): `_close_resolved` ran
        ahead of this walk, and a decision effect landing here proves the ledger
        reads — it does not make the close phase's half-write publishable. Bare,
        this would drop the close phase's doubt from `state.json` and hand the
        resume the dispatch the DW-218 crash row exists to refuse. The cycle-local
        latch itself is unchanged either way; only the mirror is at stake.

        Guarded on `_ledger_doubt_inherited` for the same reason across PROCESSES,
        and this one is the whole point of the entry rather than a corner of it. A
        walk may release only an arm it made ITSELF. Run 1 faults decision A's
        effect and dies before decision B is answered; the resume answers B, B's
        effect lands, and a bare release would drop A's verdict, open the gate and
        let the bundle commit publish A's half-write — which is verbatim the
        "`_decisions_phase` re-assigns False, so the half-recorded ledger reaches
        HEAD" defect, re-entered through the release instead of through the missing
        mirror. "The ledger reads and writes again" is a true statement about THIS
        process's last attempt and says nothing about what a previous one left on
        disk; only a human's repair plus a fresh `bmad-loop sweep` does.
        """
        if (
            self.state.sweep_ledger_in_doubt
            and not self._ledger_doubt_inherited
            and not self._close_ledger_in_doubt
        ):
            self.state.sweep_ledger_in_doubt = False
            self._save()

    def _owe_ledger_commit(self) -> bool:
        """Latch `state.sweep_ledger_commit_owed` and persist it, BEFORE a ledger
        publish whose commit is gated on that publish's own result.

        The write-result-gated publishers (`_close_resolved` on `closed`,
        `_decisions_phase` on `any_effect_landed`, and since DW-388
        `_ingest_retro_action_items` on a minted id) grade the write THIS
        invocation made, and a resume is a different invocation: a process that dies after
        `mark_done_many` or `record_decision` published but before `_commit_ledger`
        ran replays as a phase that closed nothing — the ids are already `done`,
        the answer already saved — so the guard that was unconditional before
        DW-183 skips the commit, and the closure the journal already claims stays
        dirty ahead of the cycle's bundles, where `commit_story`'s `add -A` absorbs
        it or a failed bundle's rollback discards it. Git cannot tell that dirt
        from an operator's edit; the sweep can, by persisting the debt. Same
        mutate-then-`_save()` latch as `_quarantine`, and for the same reason: the
        whole point is that a resume of this run sees it. Set before the write so
        every crash window is covered — a debt latched for a publish that then
        never happened is RETRACTED by the same invocation
        (`_retract_ledger_commit`), or, past a crash, settles as a `path_clean`
        no-op. Otherwise cleared only by the ledger-family `_commit_ledger` once
        git says the file is at HEAD; `_loop` settles an outstanding one at the
        top of a resume — unless the run's ledger doubt is on disk beside it
        (`sweep_ledger_in_doubt`, DW-218/219), which outranks it: the doubted
        bytes ARE the debt, and they stay unpublished with the debt left latched.

        Returns whether THIS call latched it. A latch already set at entry belongs
        to a previous invocation whose commit never landed — the settle at the top
        of `_loop` degraded, say — and only the invocation that latched a debt may
        retract it: a replay that closes nothing is exactly the shape the debt
        exists for, and must not read its own empty pass as proof there is
        nothing to publish."""
        if self.state.sweep_ledger_commit_owed:
            return False
        self.state.sweep_ledger_commit_owed = True
        self._save()
        return True

    def _retract_ledger_commit(self, owed_here: bool) -> None:
        """Clear the debt `_owe_ledger_commit` latched, because the publish it was
        latched for definitively landed nothing — a fault ahead of the write (the
        DW-166 degrade arms: a lock never taken, bytes nobody could read), a
        `LedgerWriteError` (the atomic write failed and the original is
        untouched), or a mutator that flipped no ids and so wrote no bytes.

        Left set, the latch would outlive the phase as a FALSE debt, and the next
        resume's settle would commit whatever the ledger file happened to be
        carrying — an operator's hand-edit, a rival writer's harvest — under a
        `chore(sweep):` message for a publish that never happened: the DW-183
        hazard back in a narrower form. `owed_here` is `_owe_ledger_commit`'s
        answer, so a debt inherited from an earlier invocation is never retracted
        here (see there). A `LedgerLockReleaseError` never reaches this: the
        publish LANDED, and that debt is real."""
        if owed_here and self.state.sweep_ledger_commit_owed:
            self.state.sweep_ledger_commit_owed = False
            self._save()

    def _remaining_estimate(self) -> int | None:
        """Sweep override of the graceful-stop hint: how many deferred-work
        entries are still open in the ledger — the work a resume would pick up.
        Like the base, a hint only: the whole body is guarded so an
        unreadable/invalid ledger returns None rather than derailing the stop."""
        try:
            ledger = self.workspace.paths.deferred_work
            # OBSERVATION arm (DW-146): a graceful-stop hint, nothing written from
            # it. The outer guard stays — it also covers `open_ids` — but routing
            # the read through the named arm is what records the classification.
            #
            # The fault is CHECKED rather than discarded, because this helper's
            # `None` and its `0` mean opposite things to the stop: `None` is "no
            # estimate", while `0` is a positive claim that a resume would pick up
            # nothing — and that number is published, in the `run-stop` journal row
            # and the graceful-stop notice. Degrading an unreadable ledger to the
            # empty text would report "0 remaining" for a file nobody could read,
            # the same fabricated answer `cli._sweep_dry_run` refuses to print.
            #
            # And the READ's fault is JOURNALED before the `None`, not merely
            # checked: the observation arm's rule is "degrade, and journal the
            # fault where a journal is in hand" — one is in hand here, and an
            # unreadable ledger is by far the likeliest way this hint goes away.
            # Scoped to the read leg, deliberately. The outer guard still answers
            # `None` silently for anything raised AFTER it (`open_ids`, the append
            # below), so `remaining: null` is not in general self-explaining; what
            # the row buys is that the one fault class the arm hands back as a
            # value gets attributed instead of collapsing into that same silence.
            text, fault = deferredwork.read_for_observation(ledger)
            if fault is not None:
                self.journal.append(
                    "sweep-remaining-estimate-unreadable",
                    ledger=str(ledger),
                    error=fault,
                )
                return None
            selection = select_entries(
                deferredwork.parse_ledger(text),
                only_ids=self.only_ids,
                min_severity=self.min_severity,
            )
            return len(selection.selected)
        except Exception:  # a hint must never break the stop
            return None

    # ------------------------------------------------------------ main loop

    def _read_cycle_ledger(
        self, ledger: Path
    ) -> tuple[str, Literal["ledger-unreadable", "ledger-inaccessible"] | None]:
        """`_loop`'s repair/write ledger read, degraded (DW-182/197). Returns
        `(text, None)` on a good read — absence spelled `or ""`, exact here because
        `open_ids("")` and `open_ids(<absent>)` say the same thing about a ledger
        nobody is writing — or `("", token)` after journaling the refusal.

        Both fault classes degrade to different tokens. Undecodable bytes
        (`LedgerReadError`) require a file repair; an OS refusal requires a
        permissions or storage repair. The `LedgerReadFault` subclass wraps OS
        read faults (DW-279) and must be caught before its decode parent, retaining
        the original OS attribution and `ledger-inaccessible` token.

        Bare, either fault ended a `--repeat` run as CRASHED at the top of cycle
        N+1, throwing away the report for cycles 1..N that had already completed.
        The refusal is announced rather than silent because this read gates the
        whole write-bearing cycle below it: nothing else in the journal would say
        why the run stopped one cycle short."""
        try:
            # REPAIR/WRITE (DW-146): this text drives migration and the whole
            # write-bearing cycle below it.
            return (deferredwork.read_for_write(ledger) or "", None)
        except (OSError, deferredwork.LedgerReadFault) as e:
            if isinstance(e, deferredwork.LedgerReadFault) and isinstance(e.__cause__, OSError):
                e = e.__cause__  # Preserve the original OS attribution.
            # The class NAME is kept beside the message because the message alone
            # ("[Errno 13] Permission denied") does not say what kind of refusal it
            # was, and this whole field is dropped from a scrubbed dump anyway —
            # the raw journal is the only reader that ever sees it.
            self.journal.append(
                "sweep-cycle-ledger-refused",
                ledger=str(ledger),
                reason="ledger-inaccessible",
                error=f"{e.__class__.__name__}: {e}",
            )
            return ("", "ledger-inaccessible")
        except deferredwork.LedgerReadError as e:
            self.journal.append(
                "sweep-cycle-ledger-refused",
                ledger=str(ledger),
                reason="ledger-unreadable",
                error=str(e),
            )
            return ("", "ledger-unreadable")

    def _stop_on_ledger_fault(
        self,
        fault: Literal["ledger-unreadable", "ledger-inaccessible"],
        *,
        cycles: int,
        ledger: Path,
    ) -> None:
        """End a repeating run on a ledger fault: one `sweep-repeat-done` write per
        token, then the shared repair notice.

        Spelled as two arms holding LITERAL `reason=`/`stop_cause=` pairs rather
        than one write passing `fault` through, because
        `test_every_repeat_stop_pairs_its_reason_with_the_same_stop_cause` parses
        this module and grades those keywords as constants — a variable token would
        typecheck, run correctly and leave the guard scanning nothing. Two literal
        arms satisfy it and still share the notice, which is the part that must not
        drift (it names a path and a precondition neither guessable nor cheap to
        get wrong twice).

        Spelled as an EXHAUSTIVE dispatch rather than an `if`/fall-through, for the
        reason `verify.unpublishable_target`'s `family` dispatch is: a THIRD token added to the
        `Literal` would otherwise typecheck at every call site and be reported
        silently as `ledger-unreadable` — a stop naming the wrong operator repair,
        which is the one failure the separate tokens exist to prevent. This reds
        under pyright the moment the union grows, before any run."""
        if fault == "ledger-inaccessible":
            self.journal.append(
                "sweep-repeat-done",
                cycles=cycles,
                reason="ledger-inaccessible",
                stop_cause="ledger-inaccessible",
            )
            self._notify_ledger_repair(
                ledger, "the deferred-work ledger could not be read mid-sweep"
            )
        elif fault == "ledger-unreadable":
            self.journal.append(
                "sweep-repeat-done",
                cycles=cycles,
                reason="ledger-unreadable",
                stop_cause="ledger-unreadable",
            )
            self._notify_ledger_repair(
                ledger, "the deferred-work ledger could not be decoded mid-sweep"
            )
        else:
            assert_never(fault)

    def _notify_ledger_repair(self, ledger: Path, headline: str) -> None:
        """The ledger-repair ATTENTION notice every ledger-fault stop takes.

        The message NAMES the file and the re-run's precondition. Neither is
        guessable: `implementation_artifacts` is configurable to any absolute path
        and the ledger may be symlinked out of the project, so "the ledger" names
        nothing an operator can open; and these stops deliberately leave the file
        DIRTY, which is exactly what `cmd_sweep`'s `worktree_clean` refusal rejects
        in the code repo (an external ledger repo is not checked), so an unqualified
        "re-run `bmad-loop sweep`" sends the human into an exit-1 they were told not
        to expect. One copy, because a second one would drift from it."""
        gates.notify(
            self.policy,
            self.run_dir,
            headline,
            f"repair {ledger} by hand, then commit or stash any changes in "
            f"{self.paths.repo_root} and re-run `bmad-loop sweep` "
            "(which requires that worktree to be clean)",
        )

    def _loop(self) -> None:
        if self.state.worker_of:
            self._bundle_worker_loop()
            return
        self._note_coordinator_unavailable()
        self._settle_parallel_units()
        ledger = self.workspace.paths.deferred_work
        cycle = max(1, self.state.sweep_cycle)
        # A regeneration refusal (DW-243/252) PAUSES from `_ensure_bundle_intent`
        # and propagates here as `RunPaused`, exactly like the migrate gate below —
        # and only when the recovery pass runs at all: see the gate just below.
        if self._ledger_unfit_to_publish():
            # DW-218/219, one gate AHEAD of `_cycle`'s dispatch gate. Read through
            # `_ledger_unfit_to_publish()` like every other consumer of the
            # verdict; here the two cycle-scoped latches are still clear, so only
            # the inherited mirror can answer. A doubt is armed only in the two
            # phases that run before dispatch, so no bundle THIS process armed a
            # doubt over can be in flight — but a bundle re-armed out of band can:
            # `bmad-loop resolve` resets an escalated bundle to PENDING, and a run
            # paused on a stop request in the withheld branch (DW-219) carries
            # that re-arm into its resume. Re-driving it here is the dispatch the
            # gate below exists to refuse — the bundle's own `commit_story` /
            # `finalize_commit` opens with a whole-tree `git add -A` that sweeps
            # the doubted ledger into HEAD — so the recovery pass is withheld
            # whole, the COMMITTING-window arm included. The bundles stay
            # nonterminal and `_warn_stranded_bundles` names them at the cycle
            # that follows; this row covers the no-open exit, which has no cycle.
            # The repair is the doubt's: a human edits the ledger and starts a
            # fresh `bmad-loop sweep`, whose triage re-bundles the still-open ids.
            inflight = [
                t.story_key
                for t in self.state.tasks.values()
                if BUNDLE_KEY_RE.match(t.story_key) and not t.terminal
            ]
            recovered = 0
            if inflight:
                # Withheld, not driven: the bundles stay nonterminal, but no work
                # happens on them, so none of their clocks may keep counting.
                for task in self.state.tasks.values():
                    if task.story_key in inflight:
                        self._close_work_clock(task)
                self.journal.append(
                    "sweep-bundles-withheld",
                    cycle=cycle,
                    bundles_not_run=len(inflight),
                    reason="ledger-unreadable",
                    story_keys=inflight,
                )
        else:
            recovered = self._finish_inflight_bundles()
        # The `--accept-baseline` latch (DW-371) covers this resume's recovery pass
        # only — consumed on both arms, so a withheld pass cannot leave it armed for
        # a later cycle's `_run_bundle` recovery.
        self._clear_accept_baseline()
        # ...and the same verdict gates the publish that follows either trigger,
        # at the call site inside the arm (the DW-246 withhold below), so a
        # trigger added later cannot reach the publisher around it.
        if recovered or self.state.sweep_ledger_commit_owed:
            # a recovered bundle's ledger restore can leave the LEDGER dirty, and
            # triage plus the first bundle baseline read it, so it is published
            # here. Only it: unrelated dirt in the same repository is left for
            # whoever owns it, so this no longer ends on a clean TREE and nothing
            # downstream may assume one. Guarded on a non-empty recovery pass, so
            # a fresh sweep spawns no git at all (see `_close_resolved` for the
            # guard inventory across all ten sites) — OR on a persisted debt: a
            # publish the already-resolved close or the decision phase landed and
            # then died before committing (`_owe_ledger_commit`). Both sites gate
            # their own commit on this invocation's write, which a replay of an
            # already-landed publish cannot show, so the debt is settled HERE,
            # before triage or a bundle baseline reads the ledger. One call, two
            # messages: the recovery one when a recovery pass ran (it covers the
            # debt too), the debt's own otherwise.
            # The LEDGER FILE (`_commit_ledger`): this publisher wrote the ledger,
            # so it names the file it published and the commit is narrowed to it.
            # Spelled off `self.workspace.paths` rather than a `ledger` local, at
            # every one of the eight publishers: `self.paths.deferred_work` is a
            # DIFFERENT file under worktree isolation, and only the workspace's
            # copy is the one a publisher just wrote.
            # ...and WITHHELD when the run already knows the ledger is unfit
            # (DW-246), journaled `sweep-ledger-commit-withheld` rather than
            # silently skipped. `recovered` is 0 under doubt by construction above,
            # so the DEBT is the only term that can reach this arm: a process that
            # armed `_record_ledger_doubt` and then died between an effect's
            # publish and its commit resumes with BOTH latches set, and the debt
            # describes exactly the bytes the doubt refuses to publish — the settle
            # would walk the half-written ledger into HEAD ahead of every gate that
            # withholds it. The doubt outranks the debt: the settle is withheld,
            # the debt stays latched, and the run ends where the doubt ends it (the
            # withheld dispatch, then `ledger-unreadable`); a fresh sweep is a NEW
            # run with fresh state, so the unsettled debt contaminates nothing.
            # Read through `_ledger_unfit_to_publish()`, the one reader; the gate
            # sits AT the call site because `_commit_ledger` has publishers that
            # deliberately stay ungated (see `_close_resolved`'s inventory).
            publish_message = (
                "chore(sweep): commit ledger after recovering in-flight bundles"
                if recovered
                else "chore(sweep): commit a ledger write an interrupted phase left unpublished"
            )
            if self._ledger_unfit_to_publish():
                self._withhold_ledger_publish(publish_message)
            else:
                self._commit_ledger(
                    publish_message,
                    path=self.workspace.paths.deferred_work,
                    family="ledger",
                )
        while True:
            # First statement of the loop body: covers the boundary right after
            # _finish_inflight_bundles on resume and between repeat cycles. A
            # request during a cycle is caught before the next _run_bundle (see
            # _cycle); one landing between cycles stops here before cycle N+1
            # re-triages.
            self._check_stop_request()
            self.state.sweep_cycle = cycle
            self._save()
            migrate_task = self.state.tasks.get(MIGRATE_KEY)
            if (
                cycle == 1
                and migrate_task is not None
                and (
                    migrate_task.phase == Phase.COMMITTING
                    or (
                        # DW-436: a latched (rejected-rewrite) recovery restores
                        # and redispatches like the TRIAGE_RUNNING one below, so
                        # an inherited doubt leaves it to the cycle doubt stop.
                        migrate_task.phase == Phase.TRIAGE_VERIFY
                        and migrate_task.migration_recovery_format != 0
                        and not (
                            migrate_task.migration_rewrite_rejected
                            and self._ledger_unfit_to_publish()
                        )
                    )
                    or (
                        # DW-314: a marked TRIAGE_RUNNING recovery redispatches,
                        # which publishes, so an inherited doubt leaves it to the
                        # cycle arm's own doubt stop below.
                        migrate_task.phase == Phase.TRIAGE_RUNNING
                        and migrate_task.migration_recovery_format != 0
                        and not self._ledger_unfit_to_publish()
                    )
                )
            ):
                # Recovery evidence, not the generic cycle reader, owns faults at
                # these durable boundaries, including unknown marker formats. A
                # cycle-reader return would let the outer engine stamp the run
                # finished and make the public resume command refuse it. Format 0
                # TRIAGE_VERIFY/TRIAGE_RUNNING are the pre-upgrade paths that
                # still need the cycle reader's live text for their legacy restart.
                self._ensure_migration("")
            elif (
                cycle == 1
                and migrate_task is not None
                and migrate_task.phase == Phase.ESCALATED
                and migrate_task.migration_commit_escalated
            ):
                # DW-405/407: a migration ESCALATED from COMMITTING is outside
                # `migration_resume` below, and its migrated ledger no longer
                # `has_legacy`, so the cycle reader would triage over an
                # uncommitted rewrite. Retry the idempotent tail on intact
                # evidence, or keep the escalation paused.
                self._resume_escalated_migration_commit(migrate_task)
            elif (
                cycle == 1
                and migrate_task is not None
                and migrate_task.phase == Phase.ESCALATED
                and not migrate_task.migration_commit_escalated
                and migrate_task.migration_recovery_format != 0
            ):
                # DW-426: every other marked escalation (TRIAGE_VERIFY,
                # TRIAGE_RUNNING) is also outside `migration_resume`, so without
                # this arm a non-legacy ledger would be triaged and an unreadable
                # one would finish the run. Keep it paused unless the operator
                # restored the legacy ledger.
                self._hold_escalated_migration(migrate_task)
            if (
                cycle == 1
                and migrate_task is not None
                and migrate_task.phase == Phase.DONE
                and migrate_task.migration_delivery_pending
            ):
                # DW-317: the host died after DONE was durable but before the
                # completion notifications were confirmed delivered. Replay them
                # (at-least-once, same delivery id) ahead of the cycle reader, so
                # a ledger fault cannot strand the latch.
                self._deliver_migration_completion(migrate_task, replay=True)
            text, ledger_fault = self._read_cycle_ledger(ledger)
            if ledger_fault is not None:
                # `cycle - 1`: this cycle did no work at all — the read that would
                # have driven it is the thing that failed — so it reports like the
                # `legacy-appeared` arm below, not like the prune carry further
                # down, whose cycle COMPLETED.
                self._stop_on_ledger_fault(ledger_fault, cycles=cycle - 1, ledger=ledger)
                return
            migrate_task = self.state.tasks.get(MIGRATE_KEY)
            migration_resume = (
                cycle == 1
                and migrate_task is not None
                and migrate_task.phase not in (Phase.DONE, Phase.ESCALATED)
            )
            if deferredwork.has_legacy(text) or migration_resume:
                if cycle > 1:
                    # freeform text appeared mid-run; _ensure_migration assumes
                    # one migration per run, so hand off to a fresh sweep
                    # `stop_cause` beside `reason`, on all five stop sites (DW-201):
                    # `diagnostics._JOURNAL_DROP_FIELDS` holds `reason` and renders it
                    # as a presence boolean, so a scrubbed dump could not tell the five
                    # stops apart at all. The same closed-slug convention `regen_cause`
                    # (DW-164) and `drop_cause` use, and for the same reason — the two
                    # carry the SAME token, so `reason` is unchanged for every reader
                    # of the raw journal.
                    self.journal.append(
                        "sweep-repeat-done",
                        cycles=cycle - 1,
                        reason="legacy-appeared",
                        stop_cause="legacy-appeared",
                    )
                    gates.notify(
                        self.policy,
                        self.run_dir,
                        "legacy ledger entries appeared mid-sweep",
                        "run a fresh `bmad-loop sweep` to migrate them",
                    )
                    return
                if self._ledger_unfit_to_publish():
                    # DW-218/219 at the one publisher that sits ABOVE the cycle:
                    # `_ensure_migration` spends a session rewriting the whole
                    # ledger and publishes the result through `_commit_ledger`,
                    # so under an inherited doubt it would normalize and commit
                    # the very bytes every gate below withholds. Reachable as a
                    # hand-repair gone sideways — the human the notice sent to
                    # edit the file pastes legacy prose in and then `resume`s
                    # instead of starting the fresh sweep it named. The doubt's
                    # OWN stop and notice, and `cycle - 1` like the arm above:
                    # this cycle did no work. Literal `reason=`/`stop_cause=`
                    # pair, as the module-parsing guard requires.
                    self.journal.append(
                        "sweep-repeat-done",
                        cycles=cycle - 1,
                        reason="ledger-unreadable",
                        stop_cause="ledger-unreadable",
                    )
                    self._notify_ledger_repair(
                        ledger, "the deferred-work ledger is not fit to publish"
                    )
                    return
                self._ensure_migration(text)
                # Same cycle, re-read after migration — and degraded on the same
                # terms as the read above, since the migration's own write is a way
                # for this read to start failing where the first one did not.
                text, ledger_fault = self._read_cycle_ledger(ledger)
                if ledger_fault is not None:
                    self._stop_on_ledger_fault(ledger_fault, cycles=cycle - 1, ledger=ledger)
                    return
            if (
                cycle == 1
                and TRIAGE_KEY not in self.state.tasks
                and not self._ledger_unfit_to_publish()
                and self._ingest_retro_action_items(text)
            ):
                # DW-388: FRESH sweeps only — cycle 1 with no triage task yet — so
                # a resumed run's cached `triage.json`, which does not re-check the
                # open set, is never perturbed by entries it did not plan over. And
                # never under the run's ledger doubt: the ingest publishes the
                # whole file. Re-read on the same terms as the migration arm above,
                # so the minted entries join THIS cycle's open set.
                text, ledger_fault = self._read_cycle_ledger(ledger)
                if ledger_fault is not None:
                    self._stop_on_ledger_fault(ledger_fault, cycles=cycle - 1, ledger=ledger)
                    return
            entries = deferredwork.parse_ledger(text)
            selection = select_entries(
                entries,
                only_ids=self.only_ids,
                min_severity=self.min_severity,
                validate_only=not self._selection_started,
            )
            self._selection_started = True
            open_now = {entry.id for entry in entries if entry.open}
            if not open_now:
                # DW-193's ROUTING half, and the reason a phase-local fix alone
                # cannot keep that entry's promise. When the crash that stranded a
                # close between `mark_done_many`'s write and its commit retired the
                # LAST open entry, this `return` fires before `_cycle` ever calls
                # `_ensure_triage`/`_close_resolved`, so no phase gate — however
                # wide — is ever reached and the durable write stays off HEAD for
                # the rest of a single-cycle run. The publish attempt therefore sits
                # ABOVE the stop rows below: a reader sees the recovered commit and
                # then the stop, in that order. The rows and the `return` beneath
                # are unchanged, and `_publish_stranded_close` degrades rather than
                # raising, so every path still ends here.
                self._publish_stranded_close(cycle)
                if cycle == 1:
                    self.journal.append("sweep-nothing-open", ledger=str(ledger))
                else:
                    self.journal.append(
                        "sweep-repeat-done",
                        cycles=cycle - 1,
                        reason="no-open",
                        stop_cause="no-open",
                    )
                # DW-251: a run that reaches this exit with the doubt armed
                # withheld every publish it was offered — the stranded-close
                # republish above withholds on the same verdict (DW-250) —
                # and then ended on `no-open` with no repair instruction at all.
                # Not because an earlier notice was lost: `gates.notify` APPENDS
                # to `<run>/ATTENTION`, which a resume shares. The gap is that the
                # class that ARMS the doubt never wrote one — the arms do not
                # notify, the withheld branch's stop check exits ahead of its row,
                # and a non-repeat run has no stop notice — so the process that
                # withheld said nothing. That holds for a resume inheriting the
                # DW-218/219 mirror and for a same-process arm alike (a refused
                # `_publish_stranded_close` or migration publish under DW-244
                # lands here in a fresh process too). So the shared notice is
                # written here, with the same headline the repeat boundary's
                # unfit stop uses, guarded on the one reader. AFTER the
                # exit's own row and BEFORE its `return`, in both arms: the rows,
                # their fields and the `return` are unchanged, no stop token is
                # added, and the notice is deliberately NOT conditional on whether
                # `_publish_stranded_close` published anything — the doubt is the
                # run's verdict, and a human repair plus a fresh `bmad-loop sweep`
                # is the only thing that clears an inherited one.
                if self._ledger_unfit_to_publish():
                    self._notify_ledger_repair(
                        ledger, "the deferred-work ledger is not fit to publish"
                    )
                return
            selected_ids = {entry.id for entry in selection.selected}
            selector = "only" if self.only_ids is not None else f"min-severity:{self.min_severity}"
            if selection.excluded:
                self.journal.append(
                    "sweep-selection-excluded",
                    cycle=cycle,
                    reason=selector,
                    dw_ids=[entry.id for entry in selection.excluded],
                )
            if selection.missing_severity:
                self.journal.append(
                    "sweep-selection-missing-severity",
                    cycle=cycle,
                    dw_ids=[entry.id for entry in selection.missing_severity],
                )
            if not selected_ids:
                if cycle == 1:
                    self.journal.append("sweep-selection-empty", reason=selector)
                else:
                    self.journal.append(
                        "sweep-repeat-done",
                        cycles=cycle - 1,
                        reason="no-selected",
                        stop_cause="no-selected",
                    )
                return
            if cycle > 1:
                self.journal.append("sweep-cycle", cycle=cycle, open=len(open_now))
            progressed = self._cycle(cycle, selected_ids)
            if self.decisions_only or not self.repeat:
                return
            if self._prune_ledger_inaccessible:
                # DW-197's half of the carry, read ABOVE the arm below so the
                # prune's own last-observed fault wins the report — the same
                # precedence that arm already applies between
                # `_prune_ledger_unreadable` and `_ledger_in_doubt`. Everything the
                # comment below argues holds verbatim: the boundary
                # `_commit_ledger` publishes the ledger, and cycle N+1 would meet
                # the same refusal at this loop's own read. `cycles=cycle` because
                # the cycle COMPLETED — that is what the prune's degrade bought.
                self._stop_on_ledger_fault("ledger-inaccessible", cycles=cycle, ledger=ledger)
                return
            if self._prune_ledger_unreadable or self._ledger_unfit_to_publish():
                # DW-182/186. `_prune_pre_answers` refused to read the ledger
                # because nothing could decode it, and that refusal has to END a
                # repeating run rather than stay inside the cycle: the boundary
                # `_commit_ledger` below PUBLISHES the ledger, so falling through
                # would commit the undecodable bytes and cycle N+1 would then
                # get no further than this loop's own read of them anyway — which
                # since DW-197 STOPS that cycle rather than crashing it, a
                # different mechanism reaching the same place. Cycle
                # `cycle` COMPLETED — that is what the prune's degrade bought —
                # so `cycles=cycle`, unlike the `legacy-appeared` arm above, which
                # fires before its cycle does any work and reports `cycle - 1`.
                # Placed above `not progressed` and `max_cycles` so it is the
                # reported reason whenever it fires; below the early return so a
                # non-repeating or `--decisions-only` run is untouched. Not a
                # pause and not recovery: the repair is a human editing the file,
                # and re-running `bmad-loop sweep` is the resume. Deliberately NOT
                # extended to the DW-176 absence refusal — an absent ledger ends
                # the next cycle cleanly on `no-open`.
                # DW-194/202/210 shares this stop: same repair and closed stop-token
                # contract. Effect faults can leave decodable bytes, so the gate
                # needs its own latch rather than relying on the prune to refuse.
                # DW-216/217/220 widen that leg to `_ledger_unfit_to_publish()`,
                # which adds the CLOSE phase's own latch — `_close_resolved` runs
                # ahead of the decision phase's `=` publish, so it cannot share the
                # flag — plus the re-apply gate's read refusal and the end-of-phase
                # probe, which both feed `_ledger_in_doubt`. All three land on THIS
                # token and no new stop: the repair is identical (a human editing
                # the file) and `_REPEAT_STOP_TOKENS` is a closed set.
                self.journal.append(
                    "sweep-repeat-done",
                    cycles=cycle,
                    reason="ledger-unreadable",
                    stop_cause="ledger-unreadable",
                )
                # The notice — which names the ledger path and the clean-worktree
                # precondition, and why both are load-bearing — lives in
                # `_notify_ledger_repair`, shared with the DW-197 stops. The
                # HEADLINE still belongs to this arm: `_prune_ledger_unreadable`
                # chooses it over `_ledger_in_doubt` for the same reason the
                # condition is ordered that way — it is the only latch that
                # observed bytes nobody could DECODE, so it is the only one that
                # may say so. The close-phase leg and the probe both reach the
                # generic "not fit to publish" wording for the same reason a
                # decodable effect fault does: what they observed was a write that
                # could not land or a read that was refused, which says nothing
                # about the bytes decoding.
                self._notify_ledger_repair(
                    ledger,
                    (
                        "the deferred-work ledger could not be decoded mid-sweep"
                        if self._prune_ledger_unreadable
                        else "the deferred-work ledger is not fit to publish"
                    ),
                )
                return
            # Publish the workspace ledger at the repeat-cycle boundary, before
            # no-progress, max-cycles, or cycle N+1. This also retries a close or
            # decision publish that degraded earlier in the cycle (DW-223) — the
            # pre-attempt degrade, which since DW-336 is only the not-a-repository
            # answer; a timeout, spawn failure or unreadable index (DW-336) and a
            # commit git was asked to make and refused (S05) raise out of that
            # phase instead, so they never reach here.
            # Keep this single site below the ledger-fault/unfit stops above;
            # non-repeat, decisions-only and no-open exits return earlier.
            # There is no landed-write gate here: even a skip-only terminal cycle
            # reaches `path_clean`, and any dirty ledger is published whole,
            # including out-of-band edits without a recovered close beside them.
            # Unrelated files stay with their owner. The whole-file trade is the
            # same as `_publish_stranded_close`; `_close_resolved` inventories the
            # ten publication sites. A ledger in no repository stays a
            # best-effort miss here too; a timeout, spawn failure or unreadable
            # index, and an attempted commit git refuses, raise, as at every
            # ledger publisher (DW-336).
            self._commit_ledger(
                "chore(sweep): commit ledger at the sweep cycle boundary",
                path=self.workspace.paths.deferred_work,
                family="ledger",
            )
            if not progressed:
                self.journal.append(
                    "sweep-repeat-done",
                    cycles=cycle,
                    reason="no-progress",
                    stop_cause="no-progress",
                )
                return
            if cycle >= self.max_cycles:
                self.journal.append(
                    "sweep-repeat-done",
                    cycles=cycle,
                    reason="max-cycles",
                    stop_cause="max-cycles",
                )
                return
            cycle += 1

    def _publish_stranded_close(self, cycle: int) -> None:
        """Publish a close whose ledger write landed but whose commit never ran,
        at `_loop`'s empty-open-set exit (DW-193).

        The RESUME-ONLY term is the CACHE, and it carries the whole
        recovery/fresh-sweep distinction with no extra state flag: `triage{suffix}
        .json` for THIS cycle exists only because a previous pass of this run
        already triaged it, so a fresh `bmad-loop sweep` over an empty-or-absent
        ledger returns here before any read and spawns no git at all — graded at the
        git seam by `test_a_fresh_nothing_open_sweep_spawns_no_git_at_the_no_open_exit`
        for THIS arm, the way `test_a_phase_that_wrote_nothing_spawns_no_git` grades
        it for the phase-local one. The CURRENT-CYCLE suffix is load-bearing for the same
        reason: under `--repeat`, cycle 1's finished `triage.json` must not
        authorize a publish at cycle 2's no-open exit, where the cycle that would
        have replayed it never ran.

        The cache is loaded the way `_ensure_triage`'s cache branch loads it —
        `_read_json` plus `validate_triage(cached, None)`, whose `None` skips the
        open-set equality re-check, which is exactly what a nothing-open resume
        needs since the ledger has moved since the plan was written. It is read
        DIRECTLY rather than through `_ensure_triage`: past that method's cache
        branch it dispatches a triage SESSION, and a nothing-open resume must never
        spend one.

        Second term: the SAME per-id evidence the phase arm uses — one read of the
        ledger through `_done_on_disk`, answering which named ids read `done` — over
        the cached plan's `already_resolved` ids AND, since DW-222, over its
        `decisions` ids. One rule at both sites — publish on positive per-id
        evidence of a landed write, never on the ledger merely being dirty — so
        everything that reader documents about what the probe does and does not
        prove applies verbatim here, including its empty-`ids` short-circuit.

        TWO PROBES combined with `or`, never one merged id list, and they are
        DIFFERENT views of the reader. The decision phase strands a close the same
        way the close phase does: `_apply_decision_effect` calls
        `deferredwork.record_decision(..., close_note=...)`, which flips the entry
        to `status: done <date>` on disk, and `_decisions_phase` publishes only at
        its own tail — so a crash between that write and that publish leaves a
        decision-phase close durable on disk and off HEAD, and when it retired the
        last open entry the resume reaches THIS exit with nothing else to run. The
        already-resolved term is `_resolved_write_pending`, the `all` view: the
        close phase closes its ids as ONE batch (`mark_done_many`), so a stranded
        batch write is every id `done`. The decision term is `_any_write_pending`,
        the `any` view (DW-249): decision closes land one effect at a time, so a
        plan with two decision ids where one is absent from the ledger — retired
        by a rival writer, or never closed at all — still carries a stranded close
        under the other, and an `all` over the pair answered False and never
        published it at this exit. Merging the two id lists into one `all` call
        would AND the terms the same way (a NARROWING of the arm that shipped);
        the `any` view makes an absent or unparseable id veto only itself. Both
        views short-circuit on empty `ids` before reading anything, the decision
        set is read ONCE, and the `or` still skips that read when the
        already-resolved term proves the write.

        THE DOUBT GATE sits above BOTH probes (DW-250), read through
        `_ledger_unfit_to_publish()` and reported through `_withhold_ledger_publish`
        with the union of both id lists in `dw_ids`. A failed decision effect can
        leave a decodable done flip without its audit line, a ledger-family refusal
        arms the same verdict (DW-244), and a crash preserves either across a
        resume; readability alone must not authorize publishing those bytes. Until
        DW-250 only the decision term read the verdict, so a resumed run holding
        persisted doubt still published the WHOLE file — the unaudited flip
        included — whenever its cached plan carried an already-resolved id that
        read `done` (the Codex P1 on #792 met the same hole from the other side:
        the `or` short-circuited past a decision-term guard), and a plan with only
        decision ids under doubt returned with no row at all. The gate is placed AFTER the cache is validated and the two id
        lists are known, and after the empty-plan short-circuit: an empty plan
        would never have published (both probes short-circuit), so there is
        nothing to decline and no row is owed — the same "only when a publish was
        about to happen" shape the three DW-246 sites have — and a fresh sweep
        returns even earlier, at the cache term, so its "no read, no git" property
        is untouched. The gate does not change the shared reader or add a phase
        gate; the phase arm's own gates are `_close_resolved`'s (DW-246).

        WHAT THE PROBE PROVES HERE is weaker than the rule's wording suggests, and
        reading it as a contradiction is the trap. This exit is reached only when
        the open set is EMPTY, so over a well-formed ledger every id still in the
        file already reads `done` — which makes the term close to a PRESENCE check
        at this one call site, for the decision ids and the already-resolved ids
        alike (and, under the `any` view, presence of ANY ONE decision id). That
        is pre-existing, not something the widening introduced: the
        already-resolved term has had exactly this property since DW-193, and it is
        tolerable for the reason `_resolved_write_pending` gives — the answer
        authorizes a COMMIT of the ledger, which is the right outcome for a durable
        close whoever wrote it. What the probe still refuses is the part that
        matters: `DWEntry.done` is deliberately not `not .open`, so an id the ledger
        does not carry and an id whose status the format cannot parse both prove
        nothing and authorize nothing, and an empty plan reaches no git at all.

        Faults DEGRADE and end on `_loop`'s own unchanged `return`. A cache that
        cannot be read or does not validate journals `sweep-triage-reload-failed`,
        the kind `_ensure_triage` already mints for exactly that; a probe fault
        journals `sweep-resolved-close-unavailable` with `dw_ids` + `error`, the row
        `_close_resolved`'s degrade arm already writes for the same read. No new
        journal kind is minted at either — reusing the two readers' own rows keeps
        the kind registry untouched. Neither publishes anything. A WITHHELD publish
        (DW-250) is the third non-publishing outcome and is not a fault: the gate
        returns before any read, on `sweep-ledger-commit-withheld`.

        No `sweep-resolved-closed` row and no phase emissions: this is a PUBLISHER,
        not a replay of `_close_resolved`. `pre_close_resolved`/`post_close_resolved`
        pairing stays inside `_cycle`, which is why the phase is not called from
        here even though it would reach the same commit.

        WHOSE DIRT CAN RIDE ALONG, the caveat the phase arm's comment states and
        that binds HARDER here. The boundary that holds is the PATHSPEC:
        `_commit_ledger` narrows both git calls to the ledger file, so an operator's
        in-flight edits anywhere ELSE in the enclosing repository stay with their
        owner (DW-183/DW-185). Inside the ledger there is no such boundary — the
        file is published WHOLE — so an out-of-band edit to it rides into the
        `chore(sweep):` commit beside whatever this arm was asked to publish. The
        phase arm has that property only while a stranded write is outstanding;
        this one keeps it FOREVER, because the probe is keyed on ids that stay
        `done` once published, so every later resume of the same cycle reaches this
        publisher again (`path_clean` no-ops it while the file matches HEAD, but an
        operator's note written months after the close is exactly what stops it
        matching). Accepted deliberately by the DW-193 decision, on the same terms
        as the phase arm: the alternative is a per-hunk publish this bookkeeping
        does not have, and a durable close left off HEAD is the worse loss.
        """
        suffix = "" if cycle == 1 else f"-{cycle}"
        triage_path = self.run_dir / f"triage{suffix}.json"
        try:
            # Use stat directly: is_file suppresses OS faults on Python 3.14,
            # while older runtimes can raise. Absence stays silent; a metadata
            # fault belongs to the same degrade as a failed cache read.
            try:
                cache_mode = triage_path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                return
            if not stat.S_ISREG(cache_mode):
                return
            cached = _read_json(triage_path)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            self.journal.append("sweep-triage-reload-failed", errors=[f"unreadable: {exc}"])
            return
        if isinstance(cached, dict):
            plan, errors = validate_triage(cached, None)
        else:
            plan, errors = None, [f"not a JSON object: {type(cached).__name__}"]
        if plan is None:
            self.journal.append("sweep-triage-reload-failed", errors=errors)
            return
        ledger = self.workspace.paths.deferred_work
        resolved_ids = [entry.id for entry in plan.already_resolved]
        decision_ids = [decision.id for decision in plan.decisions]
        if not resolved_ids and not decision_ids:
            # Nothing would have been published — both probes short-circuit on an
            # empty list — so there is nothing to decline: no read, no row, no git.
            return
        close_message = "chore(sweep): close resolved deferred-work entries"
        if self._ledger_unfit_to_publish():
            # DW-250: the run's verdict, over BOTH terms, before either probe reads.
            # The row names the union — every id this publisher declined to prove.
            self._withhold_ledger_publish(close_message, dw_ids=resolved_ids + decision_ids)
            return
        try:
            # `or`, and two calls of two VIEWS: see the docstring — the
            # already-resolved term is the `all` view, the decision term the `any`
            # view (DW-249), and one merged `all` list would AND them and narrow the
            # arm that shipped. Short-circuit is deliberate too: a plan whose
            # already-resolved ids already prove the write never reads twice.
            pending = self._resolved_write_pending(ledger, resolved_ids) or self._any_write_pending(
                ledger, decision_ids
            )
        except (deferredwork.LedgerReadError, OSError, ValueError, StateRootError) as e:
            # The UNION, because either probe can be the one that faulted and the
            # row is the operator's only account of which ids went unproven.
            self.journal.append(
                "sweep-resolved-close-unavailable",
                dw_ids=resolved_ids + decision_ids,
                error=str(e),
            )
            return
        if not pending:
            return
        # the ledger file: the write this arm publishes is a previous pass's write
        # to the ledger, so it names the file it publishes and the commit is
        # narrowed to it. The WORKSPACE's copy, for the reason the publishers above
        # spell it that way. Same message as `_close_resolved`'s two arms: the diff
        # being published IS the close of resolved entries.
        self._commit_ledger(
            close_message,
            path=self.workspace.paths.deferred_work,
            family="ledger",
        )

    def _finish_inflight_bundles(self) -> int:
        """Re-drive every bundle this run left in flight, keyed on the task's own
        persisted story_key. Returns how many were recovered.

        The base Engine._loop opens with _finish_inflight for exactly this reason;
        the sweep loop used to recover a bundle only from inside _run_bundle, which
        a cycle reaches only after re-deriving the bundle's key from the *current*
        triage plan. A re-armed bundle therefore survived a resume solely because
        the cached triage.json reloaded and re-emitted the same bundle name — lose
        that cache and a fresh triage partitions the ids under new names, silently
        orphaning the human's resolution (#94).

        Runs before the ledger is read, so a bundle it closes leaves the open set
        and no fresh triage can re-bundle those ids (validate_triage rejects a plan
        whose open_ids disagree with the ledger). A recovered bundle that defers or
        escalates keeps its ids open. A dev-leg discard never closes them; an
        in-place post-acceptance defer reopens this run's close, while an isolated
        unit's close dies with its unmerged worktree. The existing failed_ids filter
        then drops the fresh plan's overlapping bundle.

        One refusal sits between the recovery and the dispatch (DW-243/252), in
        `_ensure_bundle_intent`: a regeneration the ledger cannot serve — a read
        that faults, an absent file, or a readable ledger lacking an entry for one
        of the task's ids — PAUSES the run at the story gate on that task, and the
        `RunPaused` propagates straight through this frame to `Engine._run_inner`.
        The pass does not continue: no later in-flight bundle is re-driven and no
        cycle (hence no fresh triage) runs beside the refused task, so nothing can
        overwrite its name or re-adopt its ids while it waits. The task stays
        PENDING with its name, ids and attempt intact, the run stays un-finished,
        and `bmad-loop resume` after the repair re-enters this pass, recovers the
        same task, regenerates and re-drives it. Every refusal raises; a `True`
        return from `_ensure_bundle_intent` is the only way out.

        In a coordinating sweep this is the pass that settles every unsettled
        bundle no worker record holds (one `resolve` re-armed, a dispatch
        placeholder a crash left without its worker record, a sequential-origin
        receipt) in-process, before any admission: `_loop` runs it after
        `_settle_parallel_units` with nothing in flight. Under ledger doubt
        `_loop` skips this pass and leaves such bundles unsettled, and `_admit`'s
        whole-queue withhold under the same verdict keeps them from admission.
        Between the two guards, coordinated admission (`_prepare_bundle_task`
        with ``for_worker``) never meets an unsettled task, and it refuses one
        if it does (DW-697). A bundle a worker record still holds is skipped:
        the coordinator lands it, and re-dispatches a re-cut one (its record
        ``recut``) to a fresh worker run."""
        recovered = 0
        for task in list(self.state.tasks.values()):
            if task.settled or not BUNDLE_KEY_RE.match(task.story_key):
                continue
            if self._inflight_owned_elsewhere(task):
                # A worker run still holds it: the coordinator's to land, never
                # this pass's to drive in-process a second time.
                continue
            recovered += 1
            self.journal.append(
                "sweep-inflight-redrive",
                story_key=task.story_key,
                phase=str(task.phase),
                rearmed=task.rearmed,  # read before the recovery clears the latch
            )
            if task.reverify_from:
                # DW-522: `runs.reverify_refusal` refuses sweep runs, so a latch here
                # was not set by `resolve --reverify`. Fail closed rather than let the
                # restart arm roll the kept work back under it; the latch is spent
                # first so the escalation's save persists it cleared.
                task.reverify_from = ""
                self._escalate(task, "resolve --reverify is not supported for sweep runs")
            if self._recover_inflight_bundle(task):
                continue
            self._ensure_bundle_intent(task)  # every refusal raises RunPaused
            self._record_dispatch(task)  # idempotent: a stamped bundle keeps its order
            self._save()
            self._emit("pre_bundle", task)
            self._run_story(task)
            self._emit("post_bundle", task)
        return recovered

    def _bundle_worker_loop(self) -> None:
        """A sweep worker run's whole loop (`workerrun`): bind the one bundle its
        coordinator registered (``story_filter``), drive it to BUILT, and return.

        No triage, decision phase, cycle, grading or ledger publication runs here,
        and no ``dispatch_seq`` is stamped: the coordinator owns all of them. A
        resumed worker whose bundle is registered and unsettled takes the sweep's
        own recovery (`_recover_inflight_bundle`), then re-drives it from its intent
        document when recovery handed the dispatch back. A BUILT bundle is settled
        and nothing re-runs."""
        key = self._require_worker_shape()
        self._check_stop_request()
        task = self.state.tasks.get(key)
        if task is None:
            # Bind first: a refusal pauses with no task registered, so a resume
            # asks again.
            self._bind_worker_unit(key)
            if self._worker_bundle is None:  # pragma: no cover - bind raises instead
                raise RuntimeError(f"worker bundle {key} was not bound")
            dw_ids, bundle_file = self._worker_bundle
            task = StoryTask(
                story_key=key,
                epic=0,
                dw_ids=list(dw_ids),
                bundle_file=bundle_file,
                dispatch_base=self.state.worker_base,
            )
            if self.state.worker_carry is not None:
                # a re-cut bundle: its budget and worked time count every attempt,
                # and its session ids mint past the carried attempts'
                task.apply_spend_carry(self.state.worker_carry)
            self.state.tasks[key] = task
            self._work_clock_open(task, restart=True)
            self.journal.append("bundle-start", story_key=key, dw_ids=list(dw_ids))
            self._journal_worker_start(key)
            self._save()
            self._emit("pre_bundle", task)
            self._run_story(task)
            self._emit("post_bundle", task)
        elif not task.settled and not self._recover_inflight_bundle(task):
            self._ensure_bundle_intent(task)  # every refusal raises RunPaused
            self._save()
            self._emit("pre_bundle", task)
            self._run_story(task)
            self._emit("post_bundle", task)
        self._clear_accept_baseline()
        self._journal_worker_built(task)

    def _bind_worker_unit(self, key: str) -> None:
        """Bind a sweep worker's bundle from its coordinator's placeholder task,
        before the worker registers its own.

        The coordinator's state is read, never written. It must hold, under
        ``key`` (a bundle key), a placeholder with ids and a readable intent
        document, and a worker record naming this run. The intent bytes are copied
        verbatim into this run's ``bundles/<dirname>/intent.md`` (the dirname
        `_ensure_bundle_intent` recovers from the key) so the triage prose and any
        human decision note ride along; a re-render from the ledger would lose
        both. Any fault pauses at the story gate before a task is registered, so a
        resume binds again."""
        self._worker_bundle = None
        fault: str | None = None
        dw_ids: list[str] = []
        text = ""
        match = BUNDLE_KEY_RE.match(key)
        if match is None:
            fault = f"{key!r} is not a sweep bundle key"
        else:
            coordinator = self.state.worker_of or ""
            try:
                parent = load_state(self.run_dir.parent / coordinator)
            except Exception as e:  # noqa: BLE001 - any unreadable coordinator state refuses
                fault = f"coordinator run {coordinator} could not be read ({type(e).__name__}: {e})"
            else:
                placeholder = parent.tasks.get(key)
                record = parent.workers.get(key) or {}
                if record.get("run_id") != self.state.run_id:
                    fault = f"coordinator run {coordinator} records no worker {self.state.run_id} for it"
                elif placeholder is None or not placeholder.dw_ids:
                    fault = f"coordinator run {coordinator} holds no placeholder with ids for it"
                elif not placeholder.bundle_file:
                    fault = f"coordinator run {coordinator} records no intent document for it"
                else:
                    try:
                        text = Path(placeholder.bundle_file).read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as e:
                        fault = (
                            f"its intent document {placeholder.bundle_file} could not be read "
                            f"({type(e).__name__}: {e})"
                        )
                    else:
                        dw_ids = list(placeholder.dw_ids)
        path = Path()
        if fault is None and match is not None:
            cycle = int(match.group(1)) if match.group(1) else 1
            name = match.group(2)
            dirname = name if cycle == 1 else f"c{cycle}-{name}"
            path = self.run_dir / "bundles" / dirname / "intent.md"
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text_confined(
                    path, text, confine_root=_project_of_run_dir(self.run_dir)
                )
            except OSError as e:
                fault = f"its intent document could not be copied to {path} ({e})"
        if fault is not None:
            raise RunPaused(
                f"worker bundle {key}: {fault} — then `bmad-loop resume {self.state.run_id}`",
                PAUSE_STORY_GATE,
                key,
            )
        self._worker_bundle = (dw_ids, str(path))

    def _warn_stranded_bundles(self) -> None:
        """Invariant: _finish_inflight_bundles has driven every persisted bundle to
        a terminal phase before a cycle picks new work. A survivor means a bundle
        would be silently dropped — say so loudly rather than sweep past it."""
        stranded = [
            t.story_key
            for t in self.state.tasks.values()
            if BUNDLE_KEY_RE.match(t.story_key) and not t.terminal
        ]
        if not stranded:
            return
        # Not re-driven by this cycle: a stranded bundle's clock stops here rather
        # than counting the cycle's triage and decisions as its work.
        for task in self.state.tasks.values():
            if task.story_key in stranded:
                self._close_work_clock(task)
        self.journal.append("sweep-inflight-stranded", story_keys=stranded)
        gates.notify(
            self.policy,
            self.run_dir,
            f"{len(stranded)} sweep bundle(s) left in flight",
            "not re-driven by this cycle: " + ", ".join(stranded),
        )

    def _cycle(self, cycle: int, open_now: set[str]) -> bool:
        """One triage -> close -> decide -> bundle pass. Returns whether the
        cycle completed any addressable work — the repeat loop's progress
        predicate. Dropping a recorded decision answer counts (DW-123, widened
        from the keep-open lane to the build lanes by DW-135; DW-200's
        `effect-unlanded` lane and DW-214's `entry-not-open` screen are later
        additions that count on the same footing): the drop releases its id from a
        stored answer nothing can act on, so a later cycle's fresh triage can
        address it. The screen's id is the one exception to that second clause and
        buys the first alone — it is by construction not open, and `_loop` derives
        triage's universe from `open_ids`, so no later cycle re-raises it; what its
        drop wins is that the id stops being bound to an answer nothing can act on,
        and becomes addressable again through the out-of-band surfaces
        (`bmad-loop decisions`, the TUI modal) once the entry is re-opened.
        It cannot spin the loop —
        `_materialize_bundles` bounds each id to one drop per run, and since
        DW-124 that bound is persisted on `state`, so it holds across a
        pause/resume too and the signal fires at most once per id. Caveat: on
        crash-resume of a cycle whose only progress was already-resolved closes,
        the replayed (idempotent) closes report 0 and the run stops with
        no-progress; the same now goes for a cycle whose only would-be event is a
        drop the pre-crash run already announced and persisted, which the
        quarantine skips rather than re-signalling. Errs toward stopping, never
        loops."""
        self._emit("pre_sweep_cycle", phase=str(cycle))
        self._warn_stranded_bundles()
        plan = self._ensure_triage(open_now, cycle)
        closed = self._close_resolved(plan)
        answers, decisions_closed, effect_unlanded = self._decisions_phase(plan)
        bundles, answer_dropped = self._materialize_bundles(
            plan, answers, effect_unlanded=effect_unlanded
        )
        if self.decisions_only:
            self.journal.append("sweep-decisions-only", bundles_not_run=len(bundles))
            self._prune_pre_answers()
            self._emit("post_sweep_cycle", phase=str(cycle))
            return False
        graded_keys: list[str] = []
        if self._ledger_unfit_to_publish():
            # Undecodable bytes would crash intent creation; decodable partial
            # writes would reach HEAD through a bundle commit's `git add -A`.
            # Read through the helper (DW-216/217/220) rather than
            # `_ledger_in_doubt` directly: the close phase has a latch of its own,
            # and the helper is the one place that knows about both.
            # Preserve the item-boundary stop check even when dispatch is withheld.
            self._check_stop_request()
            if bundles:
                # Report only bundles actually withheld, with their cycle.
                self.journal.append(
                    "sweep-bundles-withheld",
                    cycle=cycle,
                    bundles_not_run=len(bundles),
                    reason="ledger-unreadable",
                )
        elif self._coordinating:
            graded_keys = self._coordinate_bundles(
                bundles, cycle, landed_earlier=self._bundles_landed_earlier(plan, cycle)
            )
        else:
            # Plan names of bundles that reached DONE this cycle: what a later
            # bundle's `after` is checked against. Seeded with the ones a resumed
            # cycle already landed, which `_materialize_bundles` dropped.
            landed: set[str] = set(self._bundles_landed_earlier(plan, cycle))
            for bundle in bundles:
                # Item boundary: a request during bundle N lets N finish through
                # commit; bundle N+1 never starts. A request landing during triage
                # reaches the first iteration here, so triage completes but zero
                # bundles run. Mid-cycle stop is resume-safe: sweep_cycle is
                # persisted, triage.json is cached, closes are idempotent, and
                # terminal tasks are skipped on re-drive.
                self._check_stop_request()
                key = self._run_bundle(bundle, cycle, landed=frozenset(landed))
                if key is not None:
                    graded_keys.append(key)
                    if self.state.tasks[key].phase == Phase.DONE:
                        landed.add(bundle.name)
        # Grade the key each bundle was actually resolved to — the one it ran
        # under, or the terminal one it was skipped as already-finished at,
        # which counts here exactly as it always has. What is never used is a
        # key re-derived from `bundle.name`: since DW-125 a bundle whose own key
        # is held by a terminal task carrying different dw_ids runs under a
        # DEDUPED name, so the re-derived key named the wrong task — the
        # finished one, whose DONE phase counted a bundle this cycle never ran,
        # in both the deduped case and the name-collision drop that runs nothing
        # at all. Reading the reported keys also keeps the lookup total: every
        # key returned here has a task by construction, where a re-derived one
        # need not.
        bundles_done = sum(1 for key in graded_keys if self.state.tasks[key].phase == Phase.DONE)
        self._prune_pre_answers()
        self._emit("post_sweep_cycle", phase=str(cycle))
        return closed > 0 or decisions_closed > 0 or bundles_done > 0 or answer_dropped

    def _prune_pre_answers(self) -> None:
        """Drop consumed pre-answers — entries built or closed this cycle have
        left the open set. Keeps the store from re-applying a stale answer (and a
        keep-open answer's audit line) on the next sweep.

        EVERY ledger-read fault degrades here rather than propagating: absence
        (DW-176), undecodable bytes (DW-182) and an `OSError` from the read itself
        (DW-197). The case for staying loud is that
        this read decides a store WRITE, so refusing to guess is right — but the
        refusal IS the refusal to guess. It keeps every answer and prunes nothing,
        so the choice is not "guess vs. crash", it is "keep the store and say so
        vs. crash the sweep". This is end-of-cycle bookkeeping, including when
        bundles were withheld or the run is decisions-only: a raise here crashes
        the cycle over cleanup, where refusal costs only consumed answers
        re-offered on the next sweep. Bytes nobody could decode are unknown open
        work for exactly the reason absence is, so they take the same journal row under a
        second fixed `reason` token rather than a kind of their own.

        The undecodable refusal is not only journaled, it is CARRIED: it sets
        `_prune_ledger_unreadable`, which `_loop` reads at the repeat boundary and
        which ends a repeating run there. Without the carry the degrade is a
        half-measure — the boundary `_commit_ledger`'s pathspec IS the ledger, so
        the very next thing a repeating run does is COMMIT the bytes this method
        just refused to read, and cycle N+1 gets no further than `_loop`'s own read
        of them regardless (which ENDS the run there since DW-197, where it used to
        crash — the carry is what keeps the corrupt bytes out of HEAD either way).
        Absence (DW-176) sets nothing, deliberately: a ledger that is gone ends the
        next cycle cleanly on `no-open` rather than stopping it at all.

        `OSError` used to propagate here, on the argument that it says nothing
        about what the ledger holds — but that was never a reason to CRASH over it
        (DW-197). Every word of the degrade above applies to it verbatim: this is
        still the last call of the cycle, the refusal still keeps every answer, and
        an EACCES/EIO here reported a fully completed cycle as crashed. It refuses
        under the same kind and a THIRD fixed token, `ledger-inaccessible`, kept
        distinct from `ledger-unreadable` because the operator repair differs
        (permissions or storage, versus editing the file) and `reason` and `error`
        are both dropped from a `bmad-loop diagnose` dump, so the token is the only
        thing that survives one. The triad reads cleanly: `ledger-absent` (not
        there), `ledger-unreadable` (there, undecodable), `ledger-inaccessible`
        (there, the OS refused). It CARRIES too, on its own latch, for the reason
        the undecodable arm carries — with the same asymmetry against absence.

        A FOURTH refusal (DW-217) sits below all three and is the only one taken
        with the ledger perfectly readable: this cycle already declared the ledger
        unfit to publish (`_ledger_unfit_to_publish`), so the open set derived from
        these bytes is not a KEEP list anybody should trust. It covers the decodable
        fault class the three reads above cannot see — a half-landed write that
        flipped a status without recording its line — where an id the aborted write
        retired would otherwise take the human's pre-answer with it, committed. It
        carries nothing: the latch it read is already `_loop`-bound.

        `_close_resolved` and `_decisions_phase` also catch `OSError` and
        `LedgerReadFault` around `mark_done_many` and `record_decision`, covering
        OS read, lock and write failures. The DW-167 re-apply gate catches its
        direct read too:
        a fault prevents repairing a stored close, leaving the entry open for a
        later cycle. Here the read protects the human's stored answers, so its
        refusal also carries to `_loop`; `_read_cycle_ledger` instead stops before
        starting work. `read_for_write` wraps OS metadata and text-read faults as
        `LedgerReadFault` (DW-279); pre-lock probes, lock and write failures
        remain raw `OSError`.
        """
        from . import decisions as decisions_store  # lazy: decisions imports sweep

        ledger = self.workspace.paths.deferred_work
        # REPAIR/WRITE (DW-146): the open set derived here decides a store write,
        # and pruning from bytes nobody could read would drop live answers.
        try:
            text = deferredwork.read_for_write(ledger)
        except (OSError, deferredwork.LedgerReadFault) as e:
            if isinstance(e, deferredwork.LedgerReadFault) and isinstance(e.__cause__, OSError):
                e = e.__cause__  # Preserve the original OS attribution.
            # THE OS REFUSED THE READ (DW-197) — EACCES, EIO, a vanished mount. The
            # ledger may be perfectly well-formed; nobody here can tell, and that is
            # precisely the undecodable case's own argument: the open set is the
            # KEEP list for a store write, so a ledger this process cannot read is
            # unknown open work, not zero of it. Same kind and same `reason`-is-a-
            # fixed-token shape as the two arms around it, under a third token,
            # with the errno text in `error` (a `_JOURNAL_DROP_FIELDS` field). The
            # class name rides beside the message because "[Errno 13] Permission
            # denied" alone does not say which refusal it was.
            self.journal.append(
                "sweep-preanswer-prune-refused",
                ledger=str(ledger),
                reason="ledger-inaccessible",
                error=f"{e.__class__.__name__}: {e}",
            )
            # ...and CARRIED, for the same reason as the decode arm below: the repeat boundary
            # commits the ledger, and cycle N+1's own read meets the same refusal.
            # Its own latch rather than the decode latch, because the two stops report
            # different closed tokens — see the declaration in `__init__`.
            self._prune_ledger_inaccessible = True
            return
        except deferredwork.LedgerReadError as e:
            # UNDECODABLE is refused for the same reason absence is (DW-182), and
            # under the same kind: the open set is the KEEP list for a store write,
            # so a ledger nobody can decode is unknown open work, not zero of it.
            # `reason` stays a FIXED token and the decode fault goes in `error`,
            # already a `diagnostics._JOURNAL_DROP_FIELDS` field. `LedgerReadError`
            # is a plain `Exception` on purpose (DW-146), so it must be named: no
            # `except OSError` upstream would ever see it.
            self.journal.append(
                "sweep-preanswer-prune-refused",
                ledger=str(ledger),
                reason="ledger-unreadable",
                error=str(e),
            )
            # ...and the refusal is CARRIED to `_loop`, beside the row rather than
            # in place of it. The repeat boundary commits the ledger, so a refusal
            # that stayed local would publish bytes nobody could decode; `_loop`
            # reads this flag right after `_cycle` and ends a repeating run on
            # `reason="ledger-unreadable"` without taking that commit. Instance
            # state, not `state` — see the declaration in `__init__`. The absence
            # arm below sets nothing: an absent ledger ends the next cycle cleanly.
            self._prune_ledger_unreadable = True
            return
        # ABSENCE is refused, not collapsed to `""` (DW-176). The `or ""` spelling
        # every observation-shaped caller uses is exact for them because
        # `open_ids("")` and `open_ids(<absent>)` say the same thing about a ledger
        # nobody is writing — but here the open set is the KEEP list for a store
        # write, so an empty one means "nothing is open, drop every answer" and a
        # ledger that vanished mid-cycle would wipe the human's whole pre-answer
        # store and (since DW-160) commit the wipe. An absent ledger is unknown
        # open work, not zero of it. The test is `is None`, never falsiness: an
        # empty-but-PRESENT ledger genuinely has zero open ids and must keep
        # pruning exactly as it does today.
        if text is None:
            self.journal.append(
                "sweep-preanswer-prune-refused", ledger=str(ledger), reason="ledger-absent"
            )
            return
        # DW-217. The read above SUCCEEDED, and that is exactly the case this arm
        # exists for: on the decodable fault class — a `record_decision` or
        # `mark_done_many` that flipped a status and then failed before writing the
        # `decision:` line — the ledger reads back perfectly, so neither the DW-182
        # undecodable refusal nor the DW-197 OS refusal fires, and the open set
        # derived from these bytes is the KEEP list for a store write. An id the
        # aborted write flipped to `done` is no longer open, so the human's
        # pre-answer for it was pruned and the deletion COMMITTED — off a ledger
        # this very cycle already declared unfit to publish.
        #
        # It sits BELOW the three read arms deliberately: they own the classes they
        # observe, each with its own fixed token and its own carry, and displacing
        # them would lose both. This is the FOURTH token and the only one taken with
        # the ledger READABLE. It sets no carry of its own — the latch it just read
        # is already on its way to `_loop` — and, like its siblings, it keeps every
        # stored answer and spawns no git.
        if self._ledger_unfit_to_publish():
            self.journal.append(
                "sweep-preanswer-prune-refused", ledger=str(ledger), reason="ledger-in-doubt"
            )
            return
        # The store lives under the project that owns `run_dir`, never
        # `self.workspace.root`: where `repo_root` names a tree DISJOINT from the
        # project the two diverge and a workspace-rooted prune trimmed a store
        # that does not exist, leaving consumed entries behind (the comment in
        # `_decisions_phase` says why the run dir is the stable anchor). Scoped
        # to the disjoint shape on purpose — in the NESTED/monorepo shape
        # (`conftest.nested_repo_root_paths`) `repo_root` is an ANCESTOR of the
        # project, so the store sits inside it and a workspace-rooted spelling
        # found the same file. The ledger read above is unaffected either way —
        # `deferred_work` hangs off `implementation_artifacts`, which stays
        # project-rooted under the override.
        project = _project_of_run_dir(self.run_dir)
        scope = decisions_store.store_scope(self.paths)
        dropped = decisions_store.prune_pre_answers(
            project, deferredwork.open_ids(text), scope=scope
        )
        if dropped:
            self.journal.append("decision-preanswers-pruned", dw_ids=dropped)
            # The STORE FILE, not the workspace root: the same divergence that
            # made the prune miss its file made the commit miss its tree (DW-160).
            # Name the file you published, the rule `_commit_ledger` states — this
            # prune writes the pre-answer store and nothing else, and the store is
            # a bare join off the project root that no config knob can move. So
            # the commit carries that one file, and the ledger this cycle's
            # decision phase may have withheld is not published by it (DW-187).
            # The ledger PUBLISHERS name the ledger for the same rule and a
            # different answer. Guarded on `dropped` above: a prune that consumed
            # nothing wrote nothing and spawns no git.
            self._commit_ledger(
                "chore(sweep): drop consumed deferred-work pre-answers",
                path=decisions_store.store_path(project, scope),
                family="store",
            )

    def _prune_dropped_pre_answer(
        self, dw_id: str, drop_cause: str, answer: dict[str, Any]
    ) -> None:
        """Retire the PROJECT-level pre-answer a just-dropped stale answer came
        from (DW-143). Part of the drop itself, not a later cleanup. `answer` is
        the value this run just dropped, and the store entry goes ONLY while it
        still equals it — see the provenance guard below.

        Why it exists: DW-124's quarantine is RUN-scoped by design, so it bounds
        the drop to one announcement per run and a NEW run re-evaluates from
        scratch. But the answer that feeds a stale drop lives in the project store,
        `pending_missed_decisions` filters out any id already usably answered
        there, and `_prune_pre_answers` retires an entry only once a later cycle
        bundles the id and closes it. While triage keeps re-asking the id as a
        DECISION instead, that never happens: every new run re-read the same stale
        answer, re-dropped it and re-notified, and no surface re-offered the id.
        Removing the entry at the drop breaks that loop from both ends — the next
        run reads no stale answer, and `bmad-loop decisions` offers the id again.

        Keep-open-only, deliberately. A dropped `build` answer (`no-intent`,
        `name-collision`) leaves its entry open to be re-asked with the stored
        answer still meaningful, where a dropped keep-open answer has no payload
        left beyond the option it named — there is nothing to preserve.

        Called AFTER `_quarantine`, which is the announce-then-persist order that
        method's docstring promises: the residual crash window (announced,
        quarantined, store not yet pruned) resumes into the DW-124 skip and the
        entry is pruned by the next run that re-drops it. The reverse order would
        leave a window in which a human's answer is already gone while the run has
        no record of having dropped it.

        Reaches the project store ONLY. `<run>/decisions.json` keeps the answer
        (the run-local audit trail is untouched by design) and so does whatever
        `decision:` line `_apply_decision_effect` landed — since DW-186 that call
        can report it wrote none, and this drop is unchanged either way. The journal
        row carries the id and the drop cause alone — no answer prose, no store
        path.

        Retires the entry ONLY while it still holds the value that was dropped.
        The dropped `answer` is this run's RUN-LOCAL copy, and `_decisions_phase`
        lets that copy win over the project store for the rest of the run — so a
        human who re-answers the id out of band while the run is paused
        (`pending_missed_decisions` screens against the store alone, never against
        a run's `decisions.json`) leaves a NEWER store entry this run has never
        evaluated. Keyed on the id alone, the removal deleted that replacement, and
        committed the deletion, on the strength of a stale copy the human had
        already superseded. `drop_pre_answer` compares before it deletes: a seeded
        copy round-trips through JSON unchanged and so equals the entry it came
        from, while a re-answer differs in at least `answered_at`, and an
        interactive in-run answer never equals a store entry at all. The surviving
        replacement is left for the NEXT run to evaluate from scratch, exactly as
        a fresh answer would be; this run stays on its own record."""
        from . import decisions as decisions_store  # lazy: decisions imports sweep

        # `_project_of_run_dir`, never `self.workspace.root`: where `repo_root`
        # names a tree DISJOINT from the project the two diverge and only the run
        # dir stays anchored to the project that owns the store (see
        # `_decisions_phase` and `_prune_pre_answers`, which resolve it the same
        # way). The nested/monorepo shape is unaffected — `repo_root` is an
        # ancestor there, so the store sits inside it.
        project = _project_of_run_dir(self.run_dir)
        scope = decisions_store.store_scope(self.paths)
        if not decisions_store.drop_pre_answer(project, dw_id, answer=answer, scope=scope):
            # Either no store entry (a run-local-only answer) or an entry that is
            # no longer the value dropped (a human's later replacement): no write,
            # no row — the store's bytes are untouched either way.
            return
        self.journal.append(
            "sweep-decision-preanswer-pruned", decision=dw_id, drop_cause=drop_cause
        )
        # Committed like `_prune_pre_answers`': `_materialize_bundles` runs ahead of
        # this cycle's bundles, and bundles need a clean baseline. The STORE FILE for
        # the same reason the removal used it — name the file you published
        # (`_commit_ledger`), and the store is a bare join off the project root.
        # Where `repo_root` names a DISJOINT tree, `workspace.root` is a separate
        # repo and a clean check there says nothing about the tree this write
        # dirtied (DW-160). Narrowed to the store, this site is also the one DW-187
        # is about: it runs LATER in the same cycle as the decision phase, so a wide
        # commit here republished the very ledger bytes that phase withheld.
        # Guarded on `drop_pre_answer` above: no store entry, no write, no git.
        self._commit_ledger(
            "chore(sweep): drop stale deferred-work pre-answer",
            path=decisions_store.store_path(project, scope),
            family="store",
        )

    def _drive_story(self, task: StoryTask) -> None:
        # no spec-approval gate for bundles: the bundle intent came from the
        # validated triage plan (and, for decision bundles, from the human).
        # The base _run_story wraps this in a worktree when isolation=worktree.
        if self._dev_phase(task):
            self._review_and_commit(task)

    # cycle 1 keeps the legacy key so pre-repeat paused runs resume unchanged;
    # "dw{N}-" (not "dw-c{N}-") so a cycle-1 bundle named "c2-foo" can never
    # collide with a cycle-2 bundle named "foo"
    def _bundle_key(self, name: str, cycle: int) -> str:
        return f"dw-{name}" if cycle == 1 else f"dw{cycle}-{name}"

    def _bundles_landed_earlier(self, plan: TriagePlan, cycle: int) -> frozenset[str]:
        """The names of ``plan``'s bundles that already landed (DONE) this cycle,
        before a resume re-materialized it: what an ``after`` is met by when its
        prerequisite is no longer on the cycle's bundle list. A landed bundle
        closed its ids, so `_materialize_bundles` drops it from a resumed cycle's
        cached plan (``entry-not-open``) and the bundle loop never sees it again.

        A bundle is matched by identity, not name: a DONE task at one of the keys
        `_bundle_name_for` can give it (its name, then the ``-2`` … ``-9``
        suffixes) whose ``dw_ids`` equal the bundle's as a set. Plan bundles
        never share an id, so no other bundle of the plan can match."""
        landed: set[str] = set()
        for bundle in plan.bundles:
            wanted = set(bundle.dw_ids)
            for attempt in range(1, 10):
                name = bundle.name if attempt == 1 else f"{bundle.name}-{attempt}"
                task = self.state.tasks.get(self._bundle_key(name, cycle))
                if task is not None and task.phase == Phase.DONE and set(task.dw_ids) == wanted:
                    landed.add(bundle.name)
                    break
        return frozenset(landed)

    def _bundle_name_for(
        self, bundle: Bundle, cycle: int, *, reserved: Collection[str] = ()
    ) -> tuple[str, int] | None:
        """The name this bundle runs under and the attempt that found it, or
        None when no key is available. Pure apart from the exhaustion record:
        the dedupe record belongs to `_run_bundle`, which is the only caller
        that knows whether the bundle went on to USE the deduped name.

        The terminal-task early return below is what makes a resume cheap: a
        bundle already finished this run is skipped rather than re-driven. It
        used to compare the KEY alone (DW-125), and the key is a pure function of
        `(name, cycle)` — so when a resume loses `<run>/triage.json`,
        `_ensure_triage` regenerates a plan whose names are re-authored freely,
        and a fresh bundle that happens to reuse a finished bundle's name was
        silently swallowed with its ids never run. `_materialize_bundles`'
        uniqueness pass cannot see this: it compares names against THIS cycle's
        list, never against persisted state.

        The bundle's identity is its `dw_ids`, so agreement is tested on those,
        as SET equality — a regenerated triage may emit the same ids in a
        different order, and treating that as a new bundle would re-run finished
        work on every cache-loss resume, a worse regression than the bug. A
        persisted EMPTY list agrees with anything: it is the pre-`dw_ids`
        `state.json` shape (`model.py` loads a missing key as `[]`), and reading
        it as divergence would re-run every bundle of every legacy paused run.

        On divergence the name gains the same bounded `-2` … `-9` suffix
        `_materialize_bundles` applies to a colliding stored name — deduping the
        NAME rather than the key alone is what keeps `_bundle_key`, the intent
        dirname and `_ensure_bundle_intent`'s key→name round-trip consistent.
        This is the third collision remedy in this file and must not be confused
        with the other two: `_materialize_bundles` DISCARDS a colliding stored
        `bundle_name` (it has `decision-<id>` beneath it) and SUFFIXES that
        fallback (which has nothing beneath it). Here a validated plan name
        collides with PERSISTED state, and suffixing is the only repair — there
        is no fallback name to reach for.

        Scoped to TERMINAL tasks deliberately: an in-flight task at the key still
        goes through `_recover_inflight_bundle` exactly as before
        (`_finish_inflight_bundles` drives persisted bundles terminal before a
        cycle picks new work, and `_warn_stranded_bundles` says so loudly when
        one survives).

        ``reserved`` holds keys other bundles of this cycle already resolved to
        before any task exists at them; each is passed over as a divergent
        finished task is. The coordinator resolves every bundle up front
        (`_coordinate_bundles`), so without it ``foo`` (deduped past a divergent
        ``dw-foo``) and ``foo-2`` would both resolve to ``dw-foo-2``. The
        sequential loop needs none: each bundle's task exists before the next one
        resolves."""
        wanted = set(bundle.dw_ids)
        for attempt in range(1, 10):
            name = bundle.name if attempt == 1 else f"{bundle.name}-{attempt}"
            key = self._bundle_key(name, cycle)
            if key in reserved:
                continue
            task = self.state.tasks.get(key)
            if task is not None and task.settled and task.dw_ids and set(task.dw_ids) != wanted:
                continue
            return name, attempt
        # Bounded, so the search is provably finite — and loud on both surfaces,
        # because the alternative is the swallowed bundle this guard exists to
        # prevent. The ids stay open for the next sweep.
        self.journal.append(
            "sweep-bundle-key-collision", name=bundle.name, dw_ids=list(bundle.dw_ids)
        )
        # Spell the KEYS, not the bare name: from cycle 2 they are `dw<N>-...`,
        # so a name-only message names nothing the operator can grep state.json
        # for.
        first = self._bundle_key(bundle.name, cycle)
        gates.notify(
            self.policy,
            self.run_dir,
            f"sweep bundle {bundle.name!r} could not be named",
            f"every key from {first} through {first}-9 (cycle {cycle}) is held by a "
            "finished bundle carrying different deferred-work ids or by another bundle "
            "of this cycle; not run: " + ", ".join(bundle.dw_ids),
        )
        return None

    def _reset_superseded_bundle_state(self, task: StoryTask) -> None:
        """Drop the per-bundle state a reset task still carries from the bundle it
        was minted for, once `_run_bundle` adopts a DIFFERENT bundle's ids onto it
        (DW-162, DW-163, DW-165). The four ids are one behavior: on divergent
        adoption the task stops owning the superseded bundle's state, so the clears
        live together and this docstring is the record of what is deliberately
        absent from them.

        Every field cleared here NAMES or BUDGETS the superseded bundle:

        - ``bundle_closes_intended`` -- the previous bundle's intended ledger
          closes. ``_carry_isolated_ledger_writes`` and the engine's post-rollback
          replay predicate both key on it, so a stale list closes ids this task
          never ran.
        - ``spec_file`` -- the superseded bundle's amended contract.
          ``_generic_bundle_prompt`` selects the restore-review prompt naming it
          (paired with ``restore_patch``), and ``Engine._record_dev_spec`` is a
          no-op once set, so a survivor would also refuse the replacement bundle's
          own spec on escalation.
        - ``restore_patch`` -- the diff of the superseded bundle's attempt.
        - ``preserve_from_attempt`` -- the claim that ``preserve_ref`` holds THIS
          task's attempt. The ref itself stays (below); the flag goes so the retry
          dev prompt does not offer the superseded bundle's work as this one's
          (#777). Git cannot tell the two apart: same run, key and baseline.
        - ``attempt`` + ``review_cycle`` + ``followup_reviews_spent`` -- reset the
          retry and review counters; clear the associated ``defer_reason`` and
          advance ``generation`` for fresh session ids. These operations follow
          ``runs._rearm_escalation_locked``. A sweep bundle runs the base engine's
          review loop, so a
          replacement inheriting an exhausted review budget would force-converge or
          defer on its first round. ``attempt`` and ``generation`` in particular are
          inseparable: zeroing ``attempt`` alone re-mints a byte-equal session id
          (see ``_rearm_generation``).

        ``resolved_redrive`` is deliberately NOT cleared (DW-165's recorded
        2026-09-07 decision): it records that a HUMAN resolved this task, which is
        a fact about the task, not a statement about which spec the task owns.
        Nor is any of the following, each for its own reason:

        - ``sessions`` -- an append-only audit trail; ``_rearm_generation``'s fresh
          id namespace is what keeps the replacement's records distinct.
        - ``bundle_file`` -- the single most bundle-naming field here, and the one
          exception: the caller OVERWRITES it two lines later with this bundle's
          freshly written ``intent.md``, so clearing it would be dead code. Nothing
          reads it in between.
        - ``isolated_ledger_carried`` / ``harvest_carry_commit_pending`` /
          ``bundle_close_carry_date`` -- the ledger-carry replay latches and the
          close carry's date (``Engine._replay_unlatched_ledger_carries``
          skips a task already latched, which WOULD strand the replacement
          bundle's own close). Safe because all three are set only on legs that have
          already reached a TERMINAL phase -- the ``_defer`` leg (DEFERRED) and
          past a unit merge (DONE / AWAITING_OPERATOR) -- and ``_run_bundle``
          returns on a terminal task before ever reaching this branch.
        - ``commit_sha`` -- names a commit that really happened; a later commit
          overwrites it.
        - ``rearmed`` -- ``_recover_inflight_bundle`` already cleared it on the
          reset that got us here.
        - ``preserve_ref`` / ``preserve_partial`` -- a ref to a rolled-back
          worktree that still exists on disk; clearing the name would orphan it
          rather than release it. Its provenance flag is cleared instead (above).
        - the ``baseline_*`` pair and ``worktree_path`` / ``branch`` -- mount and
          rollback anchors owned by the reset, not by either bundle.
        - ``dispatched_spec_file`` / ``dispatched_spec_snapshot`` -- ``Sweep``
          overrides ``_dispatched_spec_for_attempt`` to ``None`` and
          ``_requires_dispatched_spec_snapshot`` to ``False``, so a sweep task never
          binds them and a clear would be unablatable dead code.

        These clears are DEFENSIVE. No reachable sequence was demonstrated that
        strands a task with a superseded ``spec_file`` / ``restore_patch``
        (DW-162, DW-165) -- but ``_warn_stranded_bundles`` concedes an in-flight
        survivor is possible at all, so the guard makes the hazard structurally
        impossible instead of argued unreachable.

        An EMPTY persisted ``task.dw_ids`` reaches here and takes the FULL reset:
        it satisfies the divergence gate, which is exactly the reading
        ``_run_bundle`` already takes of an empty list for id adoption (that task
        genuinely has no ids and must take the bundle's). Nothing it holds is
        exempt on account of having no ids.

        Why the rearm is gated on DIVERGENCE here rather than added to
        ``_recover_inflight_bundle``'s reset tail: that tail mirrors
        ``Engine._finish_inflight``'s restart arm, which deliberately KEEPS a plain
        crash-restart's budget -- zeroing it there would let a crash-looping run
        never exhaust ``limits.max_attempts``. The two siblings that do zero
        (``_ensure_migration``'s reset, the triage reset) each gate on
        ``Phase.ESCALATED``, i.e. "the human resumed deliberately"; ESCALATED is
        terminal and so never reaches ``_recover_inflight_bundle`` at all.
        Divergent adoption is this seam's equivalent gate. Do not widen the scope
        to the agreeing (or merely reordered) re-dispatch: that is the same bundle
        the task already attempted, and its budget, spec ownership and intended
        closes are rightfully its own.
        """
        task.bundle_closes_intended = []
        task.artifact_baseline = None
        task.artifact_destination = None
        task.artifact_source_digests = None
        task.artifact_tracked_source_oids = None
        task.artifact_acceptance_identity = None
        task.artifact_payload = None
        task.artifact_publication_complete = False
        task.spec_file = None
        task.restore_patch = None
        task.preserve_from_attempt = False
        task.attempt = 0
        task.dev_usage_relaunches = 0  # refunds never exceed attempt (#959)
        task.review_cycle = 0
        task.review_usage_relaunches = 0  # refunds never exceed review_cycle (#959)
        task.followup_reviews_spent = 0
        task.defer_reason = None
        _rearm_generation(task)

    def _run_bundle(self, bundle: Bundle, cycle: int, *, landed: frozenset[str]) -> str | None:
        """Run one bundle; returns the task key it ran under, or None when no key
        was available (see `_bundle_name_for`) or a prerequisite did not land.
        `_cycle` grades progress on the returned keys, so it must never be
        re-derived from `bundle.name`.

        `landed` holds the plan names of this cycle's bundles that reached DONE.
        A bundle whose `after` names one outside it is skipped: it journals
        `sweep-bundle-prerequisite-unmet`, creates no task and starts nothing, so
        its ids stay open for a later cycle or run. The gate sits BELOW the
        settled early return, so a dependent that already finished in a previous
        resume still reports its key."""
        prepared = self._prepare_bundle_task(bundle, cycle, landed=landed)
        if prepared is None:
            return None
        key, task = prepared
        if task is None:
            return key
        # Stamped before the drive, as `Engine._loop` stamps a story, so a host
        # lost between the BUILT save and `_land_driven_unit` leaves the order
        # (and the queue entry the run-end drain retires) on disk.
        self._record_dispatch(task)
        self._save()
        self._emit("pre_bundle", task)
        self._run_story(task)
        self._emit("post_bundle", task)
        return key

    # ------------------------------------------------------- coordinated cycle

    def _coordination_unavailable_reason(self) -> str | None:
        """Why this sweep may not fan bundles out to worker runs, or None when it
        may: a v7 sweep coordinates, a nested auto-sweep included (its owner's
        ``stop`` reaches its worker runs through its ``owner_run`` pin, and the
        owner waits for them before it goes on). A v6 sweep has no worker run to
        hand a bundle to; a chained child's sweep stays sequential, though its
        chained story run fans out; a replay stays sequential, as its story run
        does."""
        if not self.state.store_topology:
            return "v6-sweep"
        if self.state.parent_initiative:
            return "chained-sweep"
        if self.state.replay_of:
            return "replay"
        return None

    def _coordination_eligible(self) -> bool:
        return self._coordination_unavailable_reason() is None

    def _note_coordinator_unavailable(self) -> None:
        """Journal `coordinator-unavailable` once per process when the policy
        asks for parallel bundles (``max_parallel > 1``) that this sweep cannot
        run, naming why (`_coordination_unavailable_reason`); its bundles then
        run one after another."""
        if self._coordinator_unavailable_noted or self.policy.scm.max_parallel <= 1:
            return
        reason = self._coordination_unavailable_reason()
        if reason is None:
            return
        self._coordinator_unavailable_noted = True
        self.journal.append("coordinator-unavailable", reason=reason)

    def _coordinate_bundles(
        self, bundles: list[Bundle], cycle: int, *, landed_earlier: frozenset[str]
    ) -> list[str]:
        """Run one cycle's bundles through the worker coordinator and return the
        keys `_cycle` grades, once nothing is in flight or queued for landing.

        Each bundle's name is resolved once (`_bundle_name_for`, each resolved key
        reserved against the bundles after it; one with no key left is skipped),
        then `_coordinate` admits them (`_admit`), polls the worker runs and lands
        their bundles in dispatch order. ``landed_earlier`` names the plan
        bundles a resumed cycle already landed (`_bundles_landed_earlier`): an
        ``after`` naming one is met. When it hands back to the sequential loop
        (`_settling`: ``max_parallel`` was lowered to 1), the bundles still
        queued run one after another through `_run_bundle`, their ``after``
        checked against the bundles that landed."""
        self._bundle_cycle = cycle
        self._bundle_queue = deque()
        self._bundle_names = {}
        self._bundle_landed_earlier = landed_earlier
        self._bundle_graded = []
        self._bundle_skipped = set()
        self._bundle_prepared = {}
        reserved: set[str] = set()
        for bundle in bundles:
            resolved = self._bundle_name_for(bundle, cycle, reserved=reserved)
            if resolved is None:
                self._bundle_skipped.add(bundle.name)
                continue
            reserved.add(self._bundle_key(resolved[0], cycle))
            self._bundle_names[bundle.name] = resolved
            self._bundle_queue.append(bundle)
        if self._coordinate_with_barrier():
            landed = set(landed_earlier) | {
                name
                for name, (resolved_name, _attempt) in self._bundle_names.items()
                if (task := self.state.tasks.get(self._bundle_key(resolved_name, cycle)))
                is not None
                and task.phase == Phase.DONE
            }
            while self._bundle_queue:
                bundle = self._bundle_queue.popleft()
                self._check_stop_request()
                key = self._run_bundle(bundle, cycle, landed=frozenset(landed))
                if key is not None:
                    self._grade_bundle(key)
                    if self.state.tasks[key].phase == Phase.DONE:
                        landed.add(bundle.name)
        return list(self._bundle_graded)

    def _coordinate_with_barrier(self) -> bool:
        """`_coordinate`, with every ledger store commit its lane owes held for the
        barrier it returns at (no worker in flight, nothing queued for landing) and
        published there once (`_publish_owed_ledger`). Workers close their ids
        early in the one shared ledger, so a whole-file store commit made while
        one is in flight would publish that bundle's close before its code landed.
        A pause, stop or crash out of the coordinator leaves the persisted latch
        for the resume (`_settle_parallel_units`)."""
        self._ledger_publish_at_barrier = True
        try:
            handoff = self._coordinate()
        finally:
            self._ledger_publish_at_barrier = False
        self._publish_owed_ledger()
        return handoff

    def _owe_ledger_publish(self) -> None:
        """Latch, and persist, the barrier's ledger store commit."""
        if not self.state.sweep_ledger_store_publish_owed:
            self.state.sweep_ledger_store_publish_owed = True
            self._save()

    def _publish_owed_ledger(self) -> None:
        """Publish the ledger store commit a coordinated cycle owes
        (`sweep_ledger_store_publish_owed`) as one whole-file
        :class:`~bmad_loop.ticketstore.StoreCommitter` commit, ``chore(sweep):
        close resolved deferred-work entries``, its code trailer the target's
        head, then clear the latch. Journaled as :meth:`_publish_bundle_close`'s
        commit is, under a ``sweep-cycle-<n>`` key since it covers every bundle
        the cycle settled. Withheld while the run holds its ledger in doubt
        (``sweep-ledger-commit-withheld``), the latch kept. A no-op without the
        latch, so a sequential sweep never reaches it."""
        if not self.state.sweep_ledger_store_publish_owed:
            return
        topology = self.store_topology
        if topology is not None and topology.store_repo is not None:
            ledger = self.paths.deferred_work
            message = "chore(sweep): close resolved deferred-work entries"
            barrier = StoryTask(story_key=f"sweep-cycle-{self.state.sweep_cycle}", epic=0)
            if self._store_ledger_to_publish(barrier, topology.store_repo, ledger, message):
                if self._ledger_unfit_to_publish():
                    self._withhold_ledger_publish(message)
                    return
                try:
                    head: str | None = verify.rev_parse_head(self.paths.repo_root)
                except verify.GitError:
                    head = None  # provenance only: the commit still lands
                self._commit_store_ledger(
                    barrier, topology.store_repo, ledger, message, code_commit=head
                )
        self.state.sweep_ledger_store_publish_owed = False
        self._save()

    def _settle_parallel_units(self) -> None:
        """Answer a resume's parallel bundles before anything reads the run's
        bundle tasks. With worker runs recorded and not yet landed
        (`_unsettled_units`), a coordinating sweep runs one settle pass: the
        coordinator over an empty queue (`_coordinate_with_barrier`), which
        re-adopts, polls and lands them in dispatch order, so the in-flight
        recovery, the ledger-doubt withhold and `_warn_stranded_bundles` never
        meet a worker's placeholder. A sweep that can no longer coordinate them
        pauses instead (`_refuse_stranded_units`), else clears a drain an earlier
        coordinator left. Then a ledger store commit a crashed barrier still owes
        is published (`_publish_owed_ledger`), before cycle 1. A sweep that never
        fanned out does nothing here."""
        if self._coordinating:
            if self._unsettled_units():
                if self._settling:
                    self.journal.append("coordinator-settling", count=len(self._unsettled_units()))
                self._coordinate_with_barrier()
        else:
            self._refuse_stranded_units()
            self._clear_stale_drain()
        self._publish_owed_ledger()

    def _settle_deferred_head(self, task: StoryTask) -> None:
        """Settle a worker run's DEFERRED bundle in the coordinator's integration
        lane, in dispatch order: a sweep worker leaves its ledger writes to its
        coordinator (`_defer`, `_carry_harvest_before_defer`). With the ledger in
        the shared ticket store the bundle's early close is reopened
        (`_reopen_ledger_after_defer`, this run's operation id), its harvested
        deferrals are carried under the integration lock
        (`_carry_harvest_before_defer`), and `_publish_deferred_ledger` is the one
        publisher of both: the carry leaves the ledger to it while this runs
        (`_store_publishes_harvest_carry`), and in a coordinated cycle it latches
        the store commit for the barrier. Each step is idempotent (the reopen
        undoes only this run's close, the carry dedupes and replays its own commit
        latch, a ledger at the store's HEAD commits nothing), so a crash before
        the lane retires the head re-runs it safely. A reopen fault propagates:
        the head stays queued for the next step. A bundle no worker ran settled
        in its own defer and is left alone."""
        if task.story_key not in self.state.workers:
            return
        self._settling_deferred_head = True
        try:
            if self.paths.in_shared_store(self.paths.deferred_work):
                self._reopen_ledger_after_defer(task)
            self._carry_harvest_before_defer(task)
            self._publish_deferred_ledger(task)
        finally:
            self._settling_deferred_head = False

    def _grade_bundle(self, key: str) -> None:
        if key not in self._bundle_graded:
            self._bundle_graded.append(key)

    def _bundle_prerequisites(self, bundle: Bundle) -> tuple[str, ...] | None:
        """The ``after`` names of ``bundle`` that did not land and never will
        this cycle (deferred, escalated, skipped, withheld or unnamed), ``()``
        when every prerequisite landed (DONE, this process or before a resume:
        `_bundles_landed_earlier`), or None while one is still queued, building
        or waiting in the lane."""
        unmet: list[str] = []
        pending = False
        for ref in bundle.after:
            if ref in self._bundle_landed_earlier:
                continue
            resolved = self._bundle_names.get(ref)
            if resolved is None or ref in self._bundle_skipped:
                unmet.append(ref)
                continue
            task = self.state.tasks.get(self._bundle_key(resolved[0], self._bundle_cycle))
            if task is None or not task.terminal:
                pending = True
            elif task.phase != Phase.DONE:
                unmet.append(ref)
        if unmet:
            return tuple(unmet)
        return None if pending else ()

    def _ledger_in_checkout(self) -> bool:
        """Whether the code repository's checkouts carry the ledger (T1): each
        worktree then writes its own copy. A worker run leaves that copy out of
        its unit commit (:meth:`_unit_commit_excluded_paths`), and its coordinator
        carries the bundle's close and harvest onto the target after the merge."""
        return self._isolated and not self.paths.in_shared_store(self.paths.deferred_work)

    def _ledger_left_out_of_unit_commit(self) -> bool:
        """A T1 worker run's unit commit leaves the ledger out
        (:meth:`_unit_commit_excluded_paths`). A ledger outside the workspace, or
        one whose place cannot be resolved, is never left out, so it is not
        snapshotted either."""
        return (
            bool(self.state.worker_of)
            and self._ledger_in_checkout()
            and self._ledger_rel()[0] is not None
        )

    def _unit_commit_excluded_paths(self, task: StoryTask) -> tuple[str, ...]:
        """The ledger, for a T1 worker's isolated unit: two in-flight bundles each
        committing a whole-file ledger would conflict, or drop the first close, on
        landing. The worktree copy keeps its close and harvest on disk for the
        gates that read it, and the coordinator's post-merge carry
        (:meth:`_carry_isolated_ledger_writes`) applies them to the main ledger
        in lane order. Any other run — sequential, a shared-store ledger, a
        ledger outside the workspace or a ``_ledger_rel`` fault — excludes
        nothing, so its unit commit is unchanged.

        A ledger that is a symlink to another file inside the workspace is
        written THROUGH the link (``atomic_write_text`` replaces the target), so
        the target is excluded too; a resolve fault keeps the single rel."""
        if not (self.state.worker_of and task.worktree_path and self._ledger_in_checkout()):
            return ()
        rel, fault = self._ledger_rel()
        if rel is None or fault is not None:
            return ()
        try:
            target = (
                self.workspace.paths.deferred_work.resolve()
                .relative_to(self.workspace.root.resolve())
                .as_posix()
            )
        except (OSError, RuntimeError, ValueError):
            return (rel,)
        return (rel,) if target == rel else (rel, target)

    def _admit(self) -> bool:
        """One admission round over the cycle's queued bundles, in plan order;
        True once the queue is empty and nothing is pending.

        A ledger the run holds in doubt withholds every queued bundle
        (`sweep-bundles-withheld`). Otherwise each bundle is walked in turn: one
        whose task already settled, or that a worker run already holds, is
        graded and dropped; one the coordinator re-cut and has not re-dispatched
        yet (`RunState.recut_pending`) is dropped ungraded, since
        `_redispatch_recut` owns it (a resume's settle pass lands it before any
        cycle, so this is a backstop); one whose ``after`` prerequisite did not
        land is skipped with its ids open (`sweep-bundle-prerequisite-unmet`,
        which in turn skips its own dependents); one whose prerequisite is still
        pending waits (`admission-held`, ``prerequisite-pending``). Once a re-cut
        latched the sweep to serial (`RunState.overlap_latched`, ``[parallel]
        serialize_after_overlap``), admission stops while any bundle is pending
        (`admission-held`, ``overlap-serialized``). An admitted bundle
        needs a free slot, and every dispatch after the first in a round
        re-probes the config digest (a drift starts the ``policy-drift`` drain);
        its task is prepared (`_prepare_bundle_task`) and dispatched to a worker
        run, which stamps its dispatch order: the lane lands bundles in admission
        order. Bundles fan out whatever ledger tier the run has: a T1 worker
        leaves the ledger out of its unit commit, so in-flight bundles never
        compete over it. A prepared task is always new here: settled keys are
        dropped above, and an unsettled one was settled by the resume pass
        (`_finish_inflight_bundles`) or, under ledger doubt, withheld with the
        whole queue."""
        cycle = self._bundle_cycle
        if self._bundle_queue and self._ledger_unfit_to_publish():
            withheld = list(self._bundle_queue)
            self._bundle_queue.clear()
            self._bundle_skipped.update(bundle.name for bundle in withheld)
            self.journal.append(
                "sweep-bundles-withheld",
                cycle=cycle,
                bundles_not_run=len(withheld),
                reason="ledger-unreadable",
            )
        max_parallel = self.policy.scm.max_parallel
        dispatched = 0
        for bundle in list(self._bundle_queue):
            name, attempt = self._bundle_names[bundle.name]
            key = self._bundle_key(name, cycle)
            task = self.state.tasks.get(key)
            if key in self.state.recut_pending:
                # Re-cut and not re-dispatched yet: `_redispatch_recut` owns it,
                # and a cycle grades it once it settled, never here while pending.
                self._bundle_queue.remove(bundle)
                continue
            if (task is not None and task.settled) or key in self.state.workers:
                self._bundle_queue.remove(bundle)
                self._grade_bundle(key)
                continue
            prerequisites = self._bundle_prerequisites(bundle)
            if prerequisites is None:
                self._note_hold(key, HOLD_PREREQUISITE_PENDING)
                continue
            if prerequisites:
                self._bundle_queue.remove(bundle)
                self._bundle_skipped.add(bundle.name)
                self.journal.append(
                    "sweep-bundle-prerequisite-unmet",
                    name=bundle.name,
                    dw_ids=list(bundle.dw_ids),
                    after=list(prerequisites),
                )
                continue
            # A re-cut latched the whole sweep to serial: nothing more is
            # admitted while any bundle is in flight, queued or re-cut pending.
            busy = frozenset({"sweep"}) if self._pending_work() else frozenset[str]()
            hold = overlap_hold("sweep", latched=frozenset(self.state.overlap_latched), busy=busy)
            if hold is not None:
                self._note_hold(key, hold)
                break
            if (
                len(self.state.in_flight_keys()) >= max_parallel
                or free_slot(self._worker_records(), max_parallel) is None
            ):
                break
            # As `TicketsEngine._admit`: a spawn in this round can drift the
            # config, so every later dispatch probes again, and a drift records
            # its drain here, ahead of any stop request lodged meanwhile.
            if dispatched and self._config_drifted():
                self._start_policy_drift_drain()
                break
            self._bundle_queue.remove(bundle)
            prepared = self._prepare_bundle_task(
                bundle, cycle, landed=None, resolved=(name, attempt), for_worker=True
            )
            if prepared is None:
                self._bundle_skipped.add(bundle.name)
                continue
            key, task = prepared
            self._grade_bundle(key)
            if task is None:
                continue
            self._bundle_prepared[key] = task
            self._dispatch_worker(key)
            dispatched += 1
        return not self._bundle_queue and not self._pending_work()

    def _recut_scope(self, task: StoryTask) -> str:
        """A re-cut latches the whole sweep to serial: bundles carry no epic,
        and any two may touch the same lines."""
        del task
        return "sweep"

    def _dispatch_placeholder(self, key: str) -> StoryTask:
        """The bundle task `_admit` prepared: its ids and the intent document
        its worker run binds (`_bind_worker_unit`)."""
        return self._bundle_prepared.pop(key)

    def _prepare_bundle_task(
        self,
        bundle: Bundle,
        cycle: int,
        *,
        landed: frozenset[str] | None,
        resolved: tuple[str, int] | None = None,
        for_worker: bool = False,
    ) -> tuple[str, StoryTask | None] | None:
        """Everything `_run_bundle` does before a bundle's dispatch: resolve its
        name (``resolved``, when the caller already holds `_bundle_name_for`'s
        answer), skip a settled task, gate on ``after``, journal a deduped key,
        then create the task or adopt the persisted one, and write its intent.

        Returns None when no key is available or a prerequisite did not land;
        ``(key, None)`` when the bundle needs nothing more (settled already, or
        driven terminal by `_recover_inflight_bundle`); else ``(key, task)``, the
        task ready to dispatch, with its ``bundle_file`` written and nothing
        saved. ``landed`` None skips the ``after`` gate: the coordinator gates
        admission itself (`_admit`). ``for_worker`` leaves a new task's work
        clock closed, since the worker run that builds it owns that clock, and
        refuses a persisted unsettled task with `RuntimeError` instead of
        recovering it: in a coordinating sweep the resume pass
        (`_finish_inflight_bundles`) has already settled every bundle no worker
        holds, or under ledger doubt `_admit` withholds its whole queue, so
        admission never meets an unsettled task (DW-697).
        Without ``for_worker`` an existing unsettled task takes
        `_recover_inflight_bundle`, as the sequential paths need."""
        if resolved is None:
            resolved = self._bundle_name_for(bundle, cycle)
        if resolved is None:
            return None
        name, attempt = resolved
        key = self._bundle_key(name, cycle)
        task = self.state.tasks.get(key)
        if task is not None and task.settled:
            return key, None  # finished (or adjudicated) in a previous resume cycle
        unmet = () if landed is None else tuple(ref for ref in bundle.after if ref not in landed)
        if unmet:
            self.journal.append(
                "sweep-bundle-prerequisite-unmet",
                name=bundle.name,
                dw_ids=list(bundle.dw_ids),
                after=list(unmet),
            )
            return None
        if attempt > 1:
            # Below the skip deliberately: the ordinary second-resume shape has
            # the deduped key ALREADY terminal and agreeing, and journaling the
            # rename up in the resolver re-announced it once per resume for a
            # bundle nothing then renamed. `original=` + `name=` so the record
            # stands on its own, the way its sibling `sweep-bundle-name-deduped`
            # does; `dw_ids` say which work the new key carries.
            self.journal.append(
                "sweep-bundle-key-deduped",
                original=bundle.name,
                name=name,
                attempt=attempt,
                dw_ids=list(bundle.dw_ids),
            )
        if task is None:
            task = StoryTask(story_key=key, epic=0, dw_ids=list(bundle.dw_ids))
            self.state.tasks[key] = task
            # A new bundle is a fresh start of its work (persisted by the save
            # below, before any session).
            if not for_worker:
                self._work_clock_open(task, restart=True)
            self.journal.append("bundle-start", story_key=key, dw_ids=list(bundle.dw_ids))
        elif for_worker:
            # DW-697: coordinated admission never recovers in-process. The resume
            # pass (`_finish_inflight_bundles`) settles every unsettled bundle no
            # worker record holds before any admission; under ledger doubt that
            # pass is skipped and `_admit` withholds its whole queue instead; and
            # `_admit` drops the worker-held and settled keys. Reaching here is an
            # invariant breach. Recovery here would drive a PROCEED receipt (accepted
            # DEV_VERIFY, COMMITTING, an env-review replay, an interrupted defer)
            # through commit inside the coordinator, outside the worker lane, and
            # routing it to a fresh worker would drop the human's resolution and
            # the accepted work, since a worker binds only ids and intent.
            raise RuntimeError(
                f"sweep admission met unsettled bundle task {key}: the resume pass "
                "(_finish_inflight_bundles) settles a bundle no worker holds, and "
                "admission never recovers one in-process"
            )
        elif self._recover_inflight_bundle(task):
            return key, None
        else:
            # DW-144 (+DW-162, DW-163, DW-165). Recovery reset the task to
            # PENDING and handed the dispatch back to us — and the intent written
            # below is THIS bundle's, not the one the persisted task was minted
            # for. `_bundle_name_for`'s dedupe is scoped to TERMINAL tasks, so a
            # non-terminal task at the key keeps the key whatever its ids are.
            # Stale task ids can reject a dev result for this bundle or make
            # `_close_bundle_ledger_when_spec_status` derive
            # `bundle_closes_intended` from the previous bundle's ids.
            #
            # Journal only on divergence but assign unconditionally: a bundle's
            # identity is its ids under SET equality (a regenerated triage may
            # reorder them, per `_bundle_name_for`), so a pure reorder is not
            # worth announcing once per resume. A persisted EMPTY list is the
            # pre-`dw_ids` `state.json` shape and reads as divergence here, which
            # is right — that task genuinely has no ids and must take these.
            if set(task.dw_ids) != set(bundle.dw_ids):
                self.journal.append(
                    "sweep-bundle-dwids-adopted",
                    story_key=key,
                    previous_dw_ids=list(task.dw_ids),
                    dw_ids=list(bundle.dw_ids),
                )
                # DW-162/163/165. Ids are not the only per-bundle field the reset
                # task carries: everything else naming or budgeting the superseded
                # bundle goes with them. It rides THIS gate — the same divergence
                # test the append above rides — and nothing else about its
                # placement is load-bearing: it never touches `task.dw_ids`.
                self._reset_superseded_bundle_state(task)
            task.dw_ids = list(bundle.dw_ids)
        dirname = name if cycle == 1 else f"c{cycle}-{name}"
        # The document has to agree with the directory it lands in and with the
        # name `_ensure_bundle_intent` recovers back out of the story key.
        written = bundle if name == bundle.name else replace(bundle, name=name)
        task.bundle_file = str(self._write_intent(written, dirname))
        return key, task

    def _recover_inflight_bundle(self, task: StoryTask) -> bool:
        """Recover a bundle task interrupted mid-flight (or re-armed after a
        human resolved its escalation via `bmad-loop resolve`): the same recovery
        as Engine._finish_inflight, including the re-drive latch so a
        human-resolved escalation is protected through every reset (mirrors
        engine.py:1163-1169).

        Returns True when the persisted PROCEED receipt carried the bundle all
        the way through accepted sync, review, and commit — the caller is done.
        Returns False once the task has been reset to PENDING, leaving the caller
        to dispatch it. A bare DEV_VERIFY + spec_file shape is insufficient: the
        pre-action decision save has the same shape for rejected decisions.

        Deliberately narrower than the base _finish_inflight: no general
        `_resumable_session` arm, so a bundle whose host died in the
        post-session window still restarts rather than replaying its recorded
        result. Lifting that is a resume-fidelity change of its own. The one
        replay it does run is an `environment` dispatch pause's (DW-523), which
        `_take_env_dispatch_pause` consumes first: nothing ran after the pause, so
        a review-dispatch pause at REVIEW_VERIFY replays its completed pass
        (returns True), and a dev-dispatch pause at PENDING returns False WITHOUT
        the rollback — none is owed: the pause came either before anything ran or
        (`_gate_relaunch`) after a usage-limited session whose rollback already
        restored the baseline. A mounted bundle with a recorded `defer_reason`
        finishes that interrupted defer first, as the base engine's `resume-defer`
        arm does (returns True). An isolated unit is discarded for the fresh mount,
        an in-place tree is the one the bundle starts from. The
        COMMITTING window IS recovered, though — same as the base engine's
        resume-commit arm (#115). The base's `_pending_salvage_session` replay
        (DW-278) is not mirrored either: a bundle whose review-timeout salvage
        latched `salvage_refile_pending` — at its handoff save, or at the
        refile's repair pause — restarts here like every other post-session
        window, so the restart arm below CLEARS the latch as the base restart
        arm does (#794 review). Left set, the abandoned product's latch would
        ride onto the replacement attempt and force `_review_and_commit` down
        the review path it exists to bypass for a latched replay. Mirroring the
        replay is the same resume-fidelity change as the `_resumable_session`
        arm and is deferred with it.

        The reset tail below deliberately does NOT zero `attempt` or re-arm the
        session-id generation: like the base restart arm it mirrors, a plain
        crash-restart keeps its budget, so zeroing here would let a crash-looping
        run never exhaust `limits.max_attempts`. The fresh budget belongs to the
        ADOPTION site instead — `_run_bundle`'s divergence branch, via
        `_reset_superseded_bundle_state`, which is reached only when the caller
        hands this task a different bundle's ids. Those superseded-state clears
        are defensive: no reachable sequence was demonstrated for DW-162 or
        DW-165; the adoption-site guard makes that hazard structurally impossible.
        """
        # The engine drives this bundle again, as `Engine._finish_inflight` opens
        # its tasks: the carry-on arms (an env-dispatch replay, the COMMITTING
        # window, the accepted DEV_VERIFY continuation) keep counting the same
        # attempt; the restart tail below zeroes `restart_worked_s` once its
        # rollback is past. (A task that arrives terminal closes at the next save.)
        self._work_clock_open(task, restart=False)
        if task.worktree_path:
            # Sweep replaces Engine._loop, so it performs Engine._finish_inflight's
            # mount-relative re-anchor itself. Accepted receipts reopen this mount
            # regardless of live policy; restart is the only path allowed to release
            # or discard its ownership before future work begins.
            task.rebase_spec_paths_on(self._mount_project(task))
        env_role = self._take_env_dispatch_pause(task)
        mounted = bool(task.worktree_path)
        restart_isolated = self._isolated and mounted
        if mounted and task.defer_reason is not None:
            # An interrupted defer: the base `_finish_inflight` arm, mirrored. The
            # isolated defer records its reason, then carries the harvest under the
            # integration lock before its terminal advance — a lock timeout, a
            # target-check pause or a carry fault leaves the bundle pre-terminal
            # with the intent and the mount intact. The restart arm below would
            # discard that mount and start a fresh attempt that clears the harvest;
            # finish the recorded decision instead. A repeat pause propagates
            # before the advance, keeping the intent for the next resume.
            self.journal.append("resume-defer", story_key=task.story_key)
            unit = self._reopen_unit(task)
            prev = self.workspace
            self.workspace = unit.workspace
            try:
                self._defer(task, task.defer_reason)
            finally:
                self.workspace = prev
            self._integrate_unit(task, unit)
            return True
        if env_role == "review" and task.phase == Phase.REVIEW_VERIFY:
            resumable = self._resumable_session(task)
            if resumable is not None and resumable[0] == "review":
                self.journal.append("resume-env-dispatch", story_key=task.story_key, role=env_role)
                # deliberate reset to the legal pre-review phase, as the base
                # engine's replay arm does
                task.phase = Phase.DEV_VERIFY
                if mounted:
                    unit = self._reopen_unit(task)
                    prev = self.workspace
                    self.workspace = unit.workspace
                    try:
                        self._review_and_commit(task, resume_result=resumable[1])
                    finally:
                        self.workspace = prev
                    self._land_driven_unit(task, unit)
                else:
                    self._review_and_commit(task, resume_result=resumable[1])
                return True
        if env_role == "dev" and task.phase == Phase.PENDING:
            # Paused at a dev dispatch gate: nothing to roll back (no session ran,
            # or a relaunch's usage-limited session was already rolled back).
            self.journal.append("resume-env-dispatch", story_key=task.story_key, role=env_role)
            if restart_isolated:
                # the unit (untouched, or a relaunch's rolled back to baseline);
                # _run_story mounts a fresh one
                self._discard_unit_for_restart(task)
            elif mounted:
                self._release_orphaned_mount(task)
            return False
        if task.phase == Phase.COMMITTING:
            # the gate+advance save landed pre-death; finish the commit
            # instead of rolling verified bundle work back (see
            # Engine._finalize_commit_phase for the re-drive contract).
            self.journal.append("resume-commit", story_key=task.story_key)
            if mounted:
                unit = self._reopen_unit(task)
                prev = self.workspace
                self.workspace = unit.workspace
                try:
                    self._finalize_commit_phase(task)
                finally:
                    self.workspace = prev
                self._land_driven_unit(task, unit)
            else:
                self._finalize_commit_phase(task)
            return True
        self.journal.append("resume-restart", story_key=task.story_key, phase=str(task.phase))
        if (
            task.phase == Phase.DEV_VERIFY
            and task.spec_file
            and self._accepted_dev_session_matches(task)
        ):
            self._save()
            if mounted:
                unit = self._reopen_unit(task)
                prev = self.workspace
                self.workspace = unit.workspace
                try:
                    self._resume_after_dev_verify(task)
                finally:
                    self.workspace = prev
                self._land_driven_unit(task, unit)
            else:
                self._resume_after_dev_verify(task)
            return True
        if restart_isolated:
            # drop the half-built worktree; _run_story mounts a fresh one
            self._discard_unit_for_restart(task)
        elif mounted:
            # Live in-place policy applies to the replacement attempt, not to an
            # incomplete attempt's mount-owned baselines, paths, and claims.
            self._release_orphaned_mount(task)
        # Abandoning this product's salvage retry: the replacement attempt owes
        # its own review decision, not the latched replay's. Cleared BEFORE the
        # rollback below, as the base restart arm does, so a rollback pause
        # persists the task unlatched.
        task.salvage_refile_pending = False
        if not restart_isolated and task.baseline_commit:
            # latch resolved_redrive so the corrected spec + restored diff stay
            # protected through every reset of this re-drive, not just this
            # first one; cause="resolved" keeps a human-initiated re-arm clear of
            # the policy pause regardless of scm.rollback_on_failure. Unsafe
            # attempt-owned authority may still require manual recovery.
            task.resolved_redrive = task.resolved_redrive or task.rearmed
            if self.state.accept_baseline:
                # `resume --accept-baseline` (DW-371), mirroring the base restart
                # arm: adopt the current checkout before the rollback.
                self._accept_current_baseline(task)
            self._rollback_or_pause(
                task, cause="resolved" if task.rearmed else "stopped", restart=True
            )
        task.rearmed = False  # past rollback (only reached when not paused)
        task.phase = Phase.PENDING  # deliberate reset, not a normal transition
        # The work starts over: `worked_s` keeps every earlier attempt.
        self._work_clock_restart(task)
        return False

    # ------------------------------------------------------------ migration

    @staticmethod
    def _migration_manifest(text: str) -> list[dict[str, Any]]:
        return [
            {
                "key": entry.key,
                "id": entry.id,
                "title": entry.title,
                "section": entry.section,
                "done": entry.done,
                "severity": entry.severity,
            }
            for entry in deferredwork.parse_legacy(text)
        ]

    def _migration_evidence_failure(
        self,
        task: StoryTask,
        detail: str,
        *,
        ledger_rival: bool = False,
        own_remedy: bool = False,
    ) -> NoReturn:
        """Refuse current-format recovery evidence without mutating the ledger.

        ``ledger_rival`` passes through to :meth:`_escalate`: True only when the
        refusal is a READABLE live ledger the restore would have overwritten
        (DW-429). ``own_remedy`` passes through too: the detail carries its own
        remedy, so the already-ESCALATED re-pause must not append the
        restore-and-delete one (DW-427)."""
        self.journal.append(
            "sweep-migration-recovery-invalid",
            story_key=MIGRATE_KEY,
            detail=detail,
        )
        self._escalate(
            task,
            f"migration recovery evidence is invalid: {detail}",
            ledger_rival=ledger_rival,
            own_remedy=own_remedy,
        )
        raise AssertionError("migration escalation returned")

    def _escalate(
        self,
        task: StoryTask,
        reason: str,
        *,
        ledger_rival: bool = False,
        own_remedy: bool = False,
    ) -> None:
        """Escalate the migrate task along legal edges only (DW-405/407/314).

        Every other task takes ``Engine._escalate`` unchanged, after
        :meth:`_reopen_unlanded_close` (DW-569). The migrate task
        can refuse from two boundaries the phase graph gives no ESCALATED edge:
        a marked ``TRIAGE_RUNNING`` recovery walks through ``TRIAGE_VERIFY``
        first, and a refusal while already ESCALATED (the escalated commit-tail
        arm) re-pauses without any transition. ``migration_commit_escalated`` is
        re-stamped on every real escalation, so a stale value can never grant a
        commit-tail retry. ``migration_ledger_rival`` (DW-429) is re-stamped
        beside it from ``ledger_rival``: True only when this escalation refused a
        readable rival ledger, which the generic ESCALATED restart then keeps.
        ``migration_rewrite_rejected`` (DW-436) is re-stamped False: an
        escalation ends the attempt whose rejection it latched.
        The already-ESCALATED re-pause arm leaves all three untouched, and appends
        the restore-the-ledger remedy unless ``own_remedy`` says the reason
        already names one (DW-427: that remedy would recreate the dirty tree the
        advanced-HEAD refusal refused).
        """
        if task.story_key != MIGRATE_KEY:
            # No code landed: reopen an isolated bundle's shared-store close
            # before the base's ESCALATED save (DW-569).
            self._reopen_unlanded_close(task)
            super()._escalate(task, reason)
            return
        if task.phase == Phase.DONE:
            # Legacy text reappearing over a DONE migration reaches the generic
            # restart, and its advanced-HEAD refusal lands here. DONE has no
            # outgoing edge, so pause without a transition — re-askable like the
            # duplicate-id refusal: every escalation action requires ESCALATED,
            # so the gate stage (whose action is "resume") is the honest one.
            gates.notify(
                self.policy,
                self.run_dir,
                f"migration refused: {task.story_key}",
                f"{reason} — `bmad-loop resume {self.state.run_id}`",
            )
            self._save()
            raise RunPaused(reason, PAUSE_STORY_GATE, MIGRATE_KEY)
        if task.phase == Phase.ESCALATED:
            if not own_remedy and "delete the migrate-*" not in reason:
                reason = (
                    f"{reason}; restore the pre-migration ledger, delete the migrate-* "
                    f"records in {self.run_dir}, then resume"
                )
            gates.notify(
                self.policy,
                self.run_dir,
                pause_title(reason, task.story_key),
                f"{display_critical_reason(reason, task.spec_file)} — resolve, then "
                f"`bmad-loop resume {self.state.run_id}`",
            )
            self._save()
            raise RunPaused(reason, PAUSE_ESCALATION, MIGRATE_KEY)
        if task.phase == Phase.TRIAGE_RUNNING:
            advance(task, Phase.TRIAGE_VERIFY)
        task.migration_commit_escalated = task.phase == Phase.COMMITTING
        task.migration_ledger_rival = ledger_rival
        task.migration_rewrite_rejected = False
        super()._escalate(task, reason)

    def _pause_uncharged_migration(
        self,
        task: StoryTask,
        reason: str,
        rewrite: str | None,
        usage_limit: UsageLimitPause | None,
    ) -> NoReturn:
        """Pause the migration uncharged, latching the ledger its session left (DW-646).

        The env-fault, parked, no-work and hook-channel-silent arms pause BEFORE
        the restore, so a session that rewrote the ledger leaves that rewrite
        live. ``migration_uncharged_rewrite`` records its digest in the same
        save that records ESCALATED, so :meth:`_hold_escalated_migration` can
        tell "nothing changed since the pause" from a later edit and put the
        pre-migration baseline back on a plain resume. ``usage_limit`` rides
        out on the ``RunPaused`` as in ``Engine._escalate_session``.
        """
        task.migration_uncharged_rewrite = _ledger_digest(rewrite)
        self._escalate_session(task, reason, usage_limit)
        raise AssertionError("migration escalation returned")

    def _ledger_untouched_since_baseline(self, task: StoryTask, head: str) -> bool:
        """Whether the commits from the task baseline to ``head`` left the ledger's
        tree entry alone (DW-646). The silent-channel remedy is "commit the fix,
        resume", which moves HEAD without touching the ledger; a commit OF the
        ledger (the session's rewrite included) must not be overwritten. A proven
        external ledger is no revision's to change. A resolution or probe fault
        answers False: uncertainty never authorizes the write. Each fault is
        journaled as ``ledger-baseline-probe-failed``, as
        ``Engine._ledger_baseline_text`` does, so the refusal is attributable."""
        assert task.baseline_commit
        rel, fault = self._ledger_rel()
        if rel is None:
            if fault is not None:
                self.journal.append(
                    "ledger-baseline-probe-failed", story_key=task.story_key, error=str(fault)
                )
                return False
            return True
        try:
            return verify.path_entry_unchanged_between(
                self.workspace.root, task.baseline_commit, head, rel
            )
        except (verify.GitError, OSError, RuntimeError) as exc:
            self.journal.append(
                "ledger-baseline-probe-failed", story_key=task.story_key, error=str(exc)
            )
            return False

    def _restore_uncharged_migration_rewrite(self, task: StoryTask, live: str | None) -> None:
        """Put the pre-migration ledger back over an uncharged pause's rewrite (DW-646).

        Runs only for a latched ``migration_uncharged_rewrite`` whose live ledger
        holds no legacy entries. Each gate refuses loudly and mutates nothing:
        HEAD must still equal the task baseline, or the commits above it must
        have left the ledger alone (legacy text written over a committed ledger
        would overwrite operator work and leave the restart a dirty tree over an
        advanced HEAD); the
        live ledger must still match the latched digest, and the baseline must
        come from validated records (a DW-315 fallback host refuses there).
        The write is a compare-and-set under ``ledger_lock``, pure text under
        the hold. On return the existing ESCALATED restart re-enters the
        migration with a fresh budget, and clears the latch.
        """
        remedy = (
            "restore the pre-migration ledger, delete the migrate-* records in "
            f"{self.run_dir}, then resume to re-enter the migration — or resolve "
            "the escalation explicitly"
        )
        if task.baseline_commit:
            head = self._migration_head(task)
            if head != task.baseline_commit and not self._ledger_untouched_since_baseline(
                task, head
            ):
                self._migration_evidence_failure(
                    task,
                    f"HEAD moved from the migration baseline {task.baseline_commit} to "
                    f"{head} after the uncharged pause and the commits above the "
                    "baseline changed the ledger (or that could not be verified), so a "
                    f"plain resume will not write the pre-migration ledger over them; "
                    f"{remedy}",
                    own_remedy=True,
                )
        latch = task.migration_uncharged_rewrite
        if _ledger_digest(live) != latch:
            self._migration_evidence_failure(
                task,
                "live ledger changed after the uncharged pause (it no longer matches "
                "the text the paused migration session left), so a plain resume will "
                f"not overwrite it; {remedy}",
                own_remedy=True,
            )
        baseline, _manifest = self._migration_baseline_and_manifest(task)
        ledger = self.workspace.paths.deferred_work
        diverged = False
        wrote = False
        with deferredwork.ledger_lock(ledger):
            # PURE TEXT ONLY under the hold.
            try:
                current = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                current = None
                diverged = True
            if diverged:
                pass
            elif current == baseline:
                pass
            elif _ledger_digest(current) == latch:
                ledger.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(ledger, baseline)
                wrote = True
            else:
                diverged = True
        if diverged:
            self._migration_evidence_failure(
                task,
                "live ledger changed underneath the uncharged pause's restore, so a "
                f"plain resume will not overwrite it; {remedy}",
                own_remedy=True,
            )
        if wrote:
            self.journal.append(
                "sweep-migration-paused-rewrite-restored",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
            )

    def _resume_escalated_migration_commit(self, task: StoryTask) -> None:
        """Retry the idempotent commit tail of a migration ESCALATED from COMMITTING.

        DW-405/407: ESCALATED is outside ``migration_resume`` and the migrated
        ledger no longer ``has_legacy``, so without this arm a plain resume
        triages over an uncommitted migrated ledger, and a commit that landed
        before the fault never earns DONE, ``sweep-migrated`` or
        ``post_migrate``. Only intact durable evidence re-enters the tail;
        anything else keeps the escalation and pauses (``_escalate``'s
        already-ESCALATED arm). A live ``has_legacy`` ledger is the operator
        remedy in progress, so it returns and the existing restart path owns it;
        refusing it here would loop the fallback-host remedy forever.
        """
        ledger = self.workspace.paths.deferred_work
        try:
            live = deferredwork.read_for_write(ledger)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(
                task, "live ledger cannot be read for commit-tail recovery"
            )
        if live is not None and deferredwork.has_legacy(live):
            return
        if task.migration_recovery_format == 0:
            # A pre-upgrade commit tail has no records to trust; keep it paused.
            self._migration_evidence_failure(task, "commit tail has no recovery marker")
        if task.migration_recovery_format != _MIGRATION_RECOVERY_FORMAT:
            self._migration_evidence_failure(task, "unknown migration recovery marker")
        baseline, manifest = self._migration_baseline_and_manifest(task)
        rewrite = self._migration_record_text(
            task, self.run_dir / _MIGRATE_REWRITE_RECORD, "rewrite"
        )
        assert rewrite is not None
        self._migration_result_evidence(task, baseline, manifest, rewrite)
        if live != rewrite:
            self._migration_evidence_failure(task, "live ledger differs from accepted rewrite")
        self.journal.append("resume-restart", story_key=MIGRATE_KEY, phase=str(task.phase))
        # The kept rewrite's commit tail carries the same attempt on: the clock
        # re-opens without zeroing `restart_worked_s`.
        self._work_clock_open(task, restart=False)
        # Leaving ESCALATED is a deliberate direct assignment, as the restart
        # branch in `_ensure_migration` does; a refusal inside the tail escalates
        # from COMMITTING again and re-stamps the flag.
        task.phase = Phase.COMMITTING
        task.migration_commit_escalated = False
        self._save()
        self._finish_migration_commit(task, baseline, manifest, rewrite)

    def _hold_escalated_migration(self, task: StoryTask) -> None:
        """Keep a marked migration ESCALATED outside COMMITTING paused (DW-426).

        ESCALATED is outside ``migration_resume``, so a marked escalation from
        ``TRIAGE_VERIFY`` or ``TRIAGE_RUNNING`` (the diverged-rival and
        unreadable-ledger refusals included) would otherwise fall through to the
        cycle reader: a non-legacy live ledger is triaged as text this migration
        never accepted, and an unreadable one takes the generic ledger-fault stop
        and finishes the run. Once ESCALATED, only an operator action may move
        the task, and both exits bypass this arm: a restored ``has_legacy``
        ledger returns here so the existing restart path re-enters the
        migration, and ``bmad-loop resolve`` re-arms the task out of ESCALATED.
        One exception (DW-646): an uncharged pause latched
        ``migration_uncharged_rewrite``, and
        :meth:`_restore_uncharged_migration_rewrite` puts the pre-migration
        ledger back when nothing changed since the pause, then returns to that
        same restart path. Anything else — non-legacy, absent or unreadable —
        re-pauses through ``_escalate``'s already-ESCALATED arm. Outside that
        restore no record is re-validated and no git, ledger or task state is
        touched.
        """
        remedy = (
            "restore the pre-migration ledger, delete the migrate-* records in "
            f"{self.run_dir}, then resume to re-enter the migration — or resolve "
            "the escalation explicitly"
        )
        ledger = self.workspace.paths.deferred_work
        try:
            live = deferredwork.read_for_write(ledger)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(
                task,
                "live ledger cannot be read, so a plain resume cannot tell whether "
                f"the pre-migration ledger was restored; {remedy}",
                own_remedy=True,
            )
        if live is not None and deferredwork.has_legacy(live):
            return
        if task.migration_uncharged_rewrite is not None:
            self._restore_uncharged_migration_rewrite(task, live)
            return
        self._migration_evidence_failure(
            task,
            "live ledger holds no legacy entries, so a plain resume would triage over "
            f"text this escalated migration never accepted; {remedy}",
            own_remedy=True,
        )

    def _migration_record_text(
        self, task: StoryTask, path: Path, label: str, *, optional: bool = False
    ) -> str | None:
        root = _project_of_run_dir(self.run_dir)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        parent_fd: int | None = None
        fd: int | None = None
        try:
            if DIR_FD_ANCHORED_WRITES:
                parent_fd = open_dir_confined(root, path.parent)
                if parent_fd is None:
                    raise _MigrationRecordInvalid(f"unconfined {label} record")
                fd = os.open(path.name, flags, dir_fd=parent_fd)
            else:
                # DW-315, fail closed after interruption: without dir-fd
                # anchoring, a lexical confinement check cannot bind the later
                # open to the same parent, so a swapped ancestor could redirect
                # this recovery-authority read. Refuse before any lstat or
                # open, `optional` included; a fresh migration never reaches
                # here because it carries its evidence in memory.
                raise _MigrationRecordInvalid(
                    f"{label} record cannot be read without dir-fd anchoring; "
                    "restore the pre-migration ledger, delete the migrate-* "
                    f"records in {path.parent}, then resume"
                )
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _MigrationRecordInvalid(f"nonregular {label} record")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = None
                return stream.read()
        except _MigrationRecordInvalid as e:
            # Keep escalation outside the OSError catch below: if its journal,
            # notification, or state save refuses, that boundary fault must
            # propagate once rather than be mistaken for another record fault.
            self._migration_evidence_failure(task, str(e))
        except (FileNotFoundError, NotADirectoryError):
            if optional:
                return None
            self._migration_evidence_failure(task, f"missing {label} record")
        except (OSError, UnicodeDecodeError):
            self._migration_evidence_failure(task, f"unreadable {label} record")
        finally:
            if fd is not None:
                os.close(fd)
            if parent_fd is not None:
                os.close(parent_fd)

    def _remove_migration_record(self, path: Path) -> None:
        """Remove a stale run record through a bound parent, or refuse (DW-315).

        With dir-fd anchoring the unlink never follows a redirected ancestor.
        Without it (DW-315) no unlink is ever attempted: an absent
        record returns, and a present one raises ``OSError`` so the caller's
        existing refusal path runs. The missing-probe is safe even through a
        redirected parent, because a fallback host never reads records back as
        recovery authority — a record hidden that way stays inert evidence.
        """
        root = _project_of_run_dir(self.run_dir)
        if DIR_FD_ANCHORED_WRITES:
            parent_fd = open_dir_confined(root, path.parent)
            if parent_fd is None:
                raise OSError(f"cannot confine stale migration record {path.name}")
            try:
                try:
                    os.unlink(path.name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
            finally:
                os.close(parent_fd)
            return
        try:
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return
        raise OSError(
            f"cannot remove stale migration record {path} without dir-fd anchoring; "
            f"delete every migrate-* record in {path.parent} by hand, then resume"
        )

    def _migration_baseline_and_manifest(self, task: StoryTask) -> tuple[str, list[dict[str, Any]]]:
        baseline = self._migration_record_text(
            task, self.run_dir / _MIGRATE_BASELINE_RECORD, "baseline"
        )
        assert baseline is not None
        raw_manifest = self._migration_record_text(
            task, self.run_dir / _MIGRATE_MANIFEST_RECORD, "manifest"
        )
        assert raw_manifest is not None
        try:
            manifest = json.loads(raw_manifest)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValueError):
            self._migration_evidence_failure(task, "malformed manifest record")
        if not isinstance(manifest, list) or not all(isinstance(item, dict) for item in manifest):
            self._migration_evidence_failure(task, "manifest record is not an object list")
        expected = self._migration_manifest(baseline)
        if manifest != expected:
            self._migration_evidence_failure(task, "manifest disagrees with accepted baseline")
        return baseline, manifest

    def _migration_result_evidence(
        self,
        task: StoryTask,
        baseline: str,
        manifest: list[dict[str, Any]],
        rewrite: str,
    ) -> dict[str, Any]:
        raw = self._migration_record_text(task, self.run_dir / _MIGRATE_RESULT_RECORD, "result")
        assert raw is not None
        try:
            result = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValueError):
            self._migration_evidence_failure(task, "malformed result record")
        if not isinstance(result, dict):
            self._migration_evidence_failure(task, "result record is not a JSON object")
        errors = validate_migration(result, manifest, snapshot_canonical(baseline), rewrite)
        if errors:
            self._migration_evidence_failure(
                task, "result record is inconsistent with accepted migration"
            )
        return result

    def _migration_head(self, task: StoryTask) -> str:
        """HEAD for the advanced-HEAD guards (DW-427/428/430).

        A probe fault is a refusal, never an answer either way, and carries its
        own remedy: the restore-the-ledger one would recreate the dirty tree."""
        try:
            return verify.rev_parse_head(self.workspace.root)
        except verify.GitError:
            self._migration_evidence_failure(
                task,
                "migration baseline cannot be verified: HEAD cannot be read — "
                "repair the repository, then resume",
                own_remedy=True,
            )

    def _migration_head_advanced(self, task: StoryTask) -> bool:
        """True when HEAD no longer equals the task baseline (DW-427/428/430)."""
        assert task.baseline_commit
        return self._migration_head(task) != task.baseline_commit

    def _refuse_advanced_migration_head(self, task: StoryTask) -> None:
        """Refuse a whole-checkout migration reset over an advanced HEAD (DW-427/428).

        :meth:`_migration_reset` rewinds to ``task.baseline_commit``, so any
        commit above it — the migration's own landed commit, or operator work
        made between a crash and the resume — would be rewound. Every reset
        site calls this first; it returns only when HEAD still equals the
        baseline. The refusal runs no reset, moves nothing and rewrites no
        ledger, and its remedy converges: with HEAD kept and the tree clean,
        the next resume re-stamps the baseline at the current HEAD instead of
        reaching a reset at all.
        """
        baseline = task.baseline_commit
        assert baseline
        head = self._migration_head(task)
        if head == baseline:
            return
        self._migration_evidence_failure(
            task,
            f"repository advanced beyond migration baseline {baseline} (HEAD {head}) — "
            "a reset would rewind the commits above it, so none ran; leave HEAD where "
            "it is, make the working tree clean (commit what to keep, discard the "
            "rest), then resume",
            own_remedy=True,
        )

    def _migration_reset(self, task: StoryTask, *, keep_ledger: bool = False) -> None:
        """Whole-checkout migration reset that parks the dirty tree first (DW-313/429).

        Every migration recovery site resets the checkout to the task baseline,
        which hard-resets tracked edits and deletes run-created untracked files
        — including unrelated operator work sharing the checkout. Park both
        halves under the attempt rollback's recovery refs before the reset
        (``refs/attempt-preserve-dirty/*`` for the tree, ``attempt-preserve/*``
        for commits above baseline), with the #340 gate: a capture that fails
        over work at risk pauses for manual recovery with the tree untouched.
        ``RecoveryFlow.safe_reset`` itself stays shared and unchanged; this is
        the sweep-side wrapper, and it still routes through ``self._safe_reset``.
        Every caller refuses an advanced HEAD first (DW-427/428), so
        ``_preserve_attempt_commits`` is only a backstop for a HEAD that moves
        between that guard and this reset.

        ``keep_ledger`` (DW-429, the ESCALATED restart when
        ``migration_ledger_rival`` is latched): the latest escalation refused a
        readable rival ledger, so observe it before the reset and put it back
        afterward by compare-and-set against the text the reset republished. An
        unreadable or absent rival re-pauses with the tree untouched; a third
        writer inside the reset window is never overwritten — it journals
        ``sweep-migration-restore-diverged`` and re-pauses (the task is still
        ESCALATED), keeping the latch, and the rival stays in the recovery ref.

        A third writer landing between that observation and the reset (DW-435)
        is caught BEFORE the reset: the worktree snapshot just parked is read
        back, and when it binds the ledger (:meth:`_snapshot_bound_ledger`) to
        text other than the observed rival, the reset never runs — journal
        ``sweep-migration-restore-diverged`` naming ``snapshot_ref`` and re-pause
        with the newer bytes still live, so the next resume keeps THEM rather
        than the older rival. Both re-pauses carry their own remedy, because the
        default restore-the-ledger one would overwrite those bytes. A snapshot
        probe fault re-pauses the same way (fail closed). Two residuals remain.
        The window between the snapshot and the reset: closing it needs a
        path-scoped or locked reset (the DW-312 class). And a third writer that
        leaves the tree clean (a tracked rival reverted to its committed blob)
        mints no snapshot, so the compare-and-set below cannot tell its bytes
        from the reset's republish and restores the older rival.
        """
        ledger = self.workspace.paths.deferred_work
        observed: str | None = None
        if keep_ledger:
            try:
                observed = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                observed = None
            if observed is None:
                self._escalate(
                    task,
                    "the rival ledger the migration escalation kept cannot be read — "
                    "re-run the sweep",
                )
        self._preserve_attempt_commits(task, allow_pause=True)
        snapshot = self._preserve_attempt_worktree(task, allow_pause=True)
        if keep_ledger and snapshot is not None:
            # DW-435: git probes, so outside any ledger_lock (#286, #735).
            bound, parked, fault = False, None, None
            try:
                bound, parked = self._snapshot_bound_ledger(snapshot)
            except (verify.GitError, OSError, RuntimeError, ValueError) as exc:
                fault = str(exc)
            if fault is not None:
                self.journal.append(
                    "ledger-snapshot-probe-failed",
                    story_key=MIGRATE_KEY,
                    snapshot_ref=snapshot,
                    error=fault,
                )
                self._escalate(
                    task,
                    f"the kept rival migration input cannot be checked against snapshot "
                    f"{snapshot}, so no reset ran — repair the repository, then resume",
                    own_remedy=True,
                )
            elif bound and parked != observed:
                self.journal.append(
                    "sweep-migration-restore-diverged",
                    story_key=MIGRATE_KEY,
                    ledger=str(ledger),
                    snapshot_ref=snapshot,
                )
                # Own remedy: the default restore-the-ledger one would overwrite
                # the newer bytes this re-pause exists to keep.
                self._escalate(
                    task,
                    f"the ledger changed after the kept rival migration input was read "
                    f"(the newer text is also parked on {snapshot}), so no reset ran — "
                    "resume to keep the ledger now on disk as the migration input "
                    "(it must still hold legacy entries)",
                    own_remedy=True,
                )
        self._safe_reset(task)
        if not keep_ledger:
            return
        # Probed BEFORE the lock: it spawns git (#286, #735).
        anchor, committed = self._ledger_baseline_text(task)
        diverged = False
        with deferredwork.ledger_lock(ledger):
            # PURE TEXT ONLY under the hold.
            try:
                current = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                current = None
                diverged = True
            if diverged:
                pass
            elif current == observed:
                pass
            elif anchor is _LedgerAnchor.BASELINE and current == committed:
                assert observed is not None
                ledger.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(ledger, observed)
            else:
                diverged = True
        if diverged:
            self.journal.append(
                "sweep-migration-restore-diverged",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
            )
            self._escalate(
                task,
                "the ledger changed underneath the kept rival migration input — "
                "re-run the sweep",
            )

    def _snapshot_bound_ledger(self, ref: str) -> tuple[bool, str | None]:
        """The ledger text a just-minted worktree snapshot captured (DW-435).

        ``(True, text)`` when the snapshot binds the ledger: it holds the path
        as a regular blob (``add -u`` of a tracked ledger, or a run-created
        untracked one), newline-normalized like :meth:`_ledger_baseline_text`
        for comparison with :func:`deferredwork.read_for_write`. ``(True,
        None)`` when a ledger tracked at the snapshot's parent is absent from
        it — ``add -u`` recorded its deletion. ``(False, None)`` when the
        snapshot says nothing about the live ledger: it is proven external, a
        non-regular entry, or absent at both revisions (a baseline-untracked or
        ignored ledger the snapshot never staged). Raises on a probe fault or
        an unresolvable ledger path; the caller fails closed.
        """
        rel, fault = self._ledger_rel()
        if fault is not None:
            raise fault
        if rel is None:
            return False, None
        root = self.workspace.root
        parent = f"{ref}^"
        if verify.path_is_non_regular_at_revision(root, ref, rel):
            return False, None
        if verify.path_is_non_regular_at_revision(root, parent, rel):
            return False, None
        blob = verify.worktree_file_bytes_at_revision(root, ref, rel)
        if blob is None:
            tracked = verify.worktree_file_bytes_at_revision(root, parent, rel) is not None
            return tracked, None
        text = blob.decode("utf-8")
        return True, text.replace("\r\n", "\n").replace("\r", "\n")

    def _restore_accepted_migration(self, task: StoryTask, baseline: str, rewrite: str) -> None:
        """Restore a validated rewrite by compare-and-set, never over a rival."""
        try:
            current_head = verify.rev_parse_head(self.workspace.root)
        except verify.GitError:
            self._migration_evidence_failure(task, "migration baseline cannot be verified")
        if not task.baseline_commit or current_head != task.baseline_commit:
            self._migration_evidence_failure(task, "repository advanced beyond migration baseline")
        try:
            current = deferredwork.read_for_write(self.workspace.paths.deferred_work)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(
                task, "live ledger cannot be compared with recovery records"
            )
        if current not in (baseline, rewrite):
            self._migration_evidence_failure(
                task,
                "live ledger diverged from migration recovery records",
                ledger_rival=True,
            )
        self._migration_reset(task)
        diverged = False
        read_fault = False
        ledger = self.workspace.paths.deferred_work
        with deferredwork.ledger_lock(ledger):
            try:
                current = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                current = None
                diverged = True
                read_fault = True
            if not diverged and current == rewrite:
                ledger.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(ledger, baseline)
            elif not diverged and current == baseline:
                pass
            else:
                diverged = True
        if diverged:
            self.journal.append(
                "sweep-migration-restore-diverged",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
            )
            self._escalate(
                task,
                "the ledger changed underneath the failed migration attempt — re-run the sweep",
                ledger_rival=not read_fault,
            )

    def _restore_running_migration_baseline(self, task: StoryTask) -> str:
        """Put the durable baseline back under an interrupted marked session (DW-314).

        Two callers in :meth:`_ensure_migration`: the marked ``TRIAGE_RUNNING``
        restore (a session died mid-rewrite), and the marked ``TRIAGE_VERIFY``
        resume whose ``migration_rewrite_rejected`` latch proves the
        validation-retry leg was interrupted after rejecting a rewrite (DW-436:
        a crash, or a #340/``safe_reset`` pause before or inside its reset).
        Durable ``TRIAGE_RUNNING`` — or that latch — gives the rejected
        session's live residue to this restore, so the snapshot may replace
        bytes equal to the pre-reset observation (or to the text the reset
        itself republished). Git
        cleanliness decides nothing here: an ignored or baseline-untracked
        ledger holding the session's partial bytes leaves the tree clean. Only a
        value that changed after the observation is a rival, which escalates
        rather than being overwritten. A dirty tree over a HEAD that moved past
        the baseline refuses before any reset (DW-428). Idempotent across a
        crash before the caller's ``PENDING`` save (which also clears the
        baseline so the redispatch re-stamps the current HEAD, DW-430): the next
        pass finds live == baseline and writes nothing. Returns the baseline
        text the replacement session grades.
        """
        if task.migration_recovery_format != _MIGRATION_RECOVERY_FORMAT:
            self._migration_evidence_failure(task, "unknown migration recovery marker")
        baseline, _manifest = self._migration_baseline_and_manifest(task)
        ledger = self.workspace.paths.deferred_work
        try:
            observed = deferredwork.read_for_write(ledger)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(
                task, "live ledger cannot be read for interrupted-session recovery"
            )
        self.journal.append("resume-restart", story_key=MIGRATE_KEY, phase=str(task.phase))
        anchor: _LedgerAnchor = _LedgerAnchor.NONE
        committed: str | None = None
        if task.baseline_commit and not verify.worktree_clean(
            self.workspace.root, project=self.workspace.paths.project
        ):
            # Non-ledger residue of the dead session; the ledger itself is
            # decided below against the snapshot, never re-baselined.
            self._refuse_advanced_migration_head(task)
            self._migration_reset(task)
            # Probed BEFORE the lock: it spawns git (#286, #735).
            anchor, committed = self._ledger_baseline_text(task)
        diverged = False
        read_fault = False
        with deferredwork.ledger_lock(ledger):
            # PURE TEXT ONLY under the hold.
            try:
                current = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                current = None
                diverged = True
                read_fault = True
            if diverged:
                pass
            elif current == baseline:
                pass
            elif current == observed or (anchor is _LedgerAnchor.BASELINE and current == committed):
                ledger.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(ledger, baseline)
            else:
                diverged = True
        if diverged:
            self.journal.append(
                "sweep-migration-restore-diverged",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
            )
            self._escalate(
                task,
                "the ledger changed underneath the interrupted migration session — "
                "re-run the sweep",
                ledger_rival=not read_fault,
            )
        return baseline

    def _escalated_snapshot_plan(self, task: StoryTask) -> tuple[str, str | None, bool] | None:
        """Decide the input of a format-1 ESCALATED restart, read-only (DW-439).

        A rejected rewrite that still carries legacy content survives into a
        clean restart wherever ``reset --hard`` republishes no ledger text: an
        ignored, baseline-untracked or external ledger. The critical-reason,
        env-fault and parked escalations after a session, and the site-3
        advanced-HEAD refusal, all leave it there, and the generic restart would
        grade it — losing the legacy items it dropped. Runs BEFORE the
        ESCALATED mutations (a refusal re-pauses persisting none of them, as
        DW-427) and while ``task.baseline_commit`` still names the escalated
        attempt's baseline, which the anchor probe needs.

        Returns ``None`` to keep today's input (records unreadable by doctrine
        on a fallback host, records deleted by the operator, or a ledger git
        republishes at the baseline), else ``(snapshot, observed, restore)``:
        the ``migrate-baseline.md`` text, the live ledger it was compared with,
        and whether :meth:`_restore_escalated_snapshot` must write it back.
        """
        if not DIR_FD_ANCHORED_WRITES:
            # DW-315: records are unreadable here; refusing would loop past the
            # documented delete-the-records remedy.
            self.journal.append(
                "sweep-migration-snapshot-restore", story_key=MIGRATE_KEY, outcome="no-dir-fd"
            )
            return None
        snapshot = self._migration_record_text(
            task, self.run_dir / _MIGRATE_BASELINE_RECORD, "baseline", optional=True
        )
        if snapshot is None:
            # The operator deleted the records (the escalation's own remedy).
            self.journal.append(
                "sweep-migration-snapshot-restore", story_key=MIGRATE_KEY, outcome="no-snapshot"
            )
            return None
        remedy = "fix the fault, then resume — or resolve the escalation explicitly"
        ledger = self.workspace.paths.deferred_work
        try:
            observed = deferredwork.read_for_write(ledger)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(
                task,
                "live ledger cannot be compared with the migration snapshot, so a "
                f"plain resume cannot tell which input to migrate; {remedy}",
                own_remedy=True,
            )
        if observed == snapshot:
            return snapshot, observed, False
        anchor, committed = self._ledger_baseline_text(task)
        if anchor is _LedgerAnchor.BASELINE and committed is not None:
            # Git owns the ledger: a clean tree holds a committed blob (the
            # snapshot at an unchanged HEAD, an operator commit the DW-430
            # re-stamp adopts at an advanced one) and a dirty one is reset.
            return None
        if anchor is _LedgerAnchor.NONE:
            self._migration_evidence_failure(
                task,
                "the ledger's baseline cannot be probed, so a plain resume cannot tell "
                f"whether the live ledger or the migration snapshot is the input; {remedy}",
                own_remedy=True,
            )
        return snapshot, observed, True

    def _restore_escalated_snapshot(
        self, task: StoryTask, snapshot: str, observed: str | None
    ) -> None:
        """Write the DW-439 snapshot back by compare-and-set, never over a rival.

        Runs after the restart's dirty-arm reset (if any), which cannot have
        republished this ledger: the plan admits only ledgers git does not own
        at the baseline. It runs BEFORE the stale-baseline clear, so a re-pause
        here keeps the baseline the next plan's anchor probe needs. Pure text
        under ``ledger_lock``. A value that is neither the snapshot nor the
        pre-reset observation, or a read fault, journals
        ``sweep-migration-restore-diverged`` and re-pauses (the task is still
        ESCALATED, so ``_escalate`` takes its re-pause arm): that re-pause
        persists only the attempt/generation mutations, like the DW-429 keep
        path. A READABLE divergence also latches ``migration_ledger_rival``, so
        the next restart keeps that value (DW-429) instead of restoring over
        it; a read fault latches nothing. Each carries its own remedy.
        """
        ledger = self.workspace.paths.deferred_work
        diverged = False
        read_fault = False
        wrote = False
        with deferredwork.ledger_lock(ledger):
            # PURE TEXT ONLY under the hold.
            try:
                current = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                current = None
                diverged = True
                read_fault = True
            if diverged:
                pass
            elif current == snapshot:
                pass
            elif current == observed:
                ledger.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(ledger, snapshot)
                wrote = True
            else:
                diverged = True
        if diverged:
            self.journal.append(
                "sweep-migration-restore-diverged",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
            )
            if read_fault:
                reason = (
                    "the ledger cannot be read for the escalated migration's snapshot "
                    "restore — fix the fault, then resume"
                )
            else:
                # The already-ESCALATED arm re-stamps nothing, so latch here.
                task.migration_ledger_rival = True
                reason = (
                    "the ledger changed underneath the escalated migration's snapshot "
                    "restore — resume to migrate the ledger now on disk (restore the "
                    "pre-migration ledger first to migrate that instead)"
                )
            self._escalate(task, reason, own_remedy=True)
        if wrote:
            # `outcome` is a closed slug (DW-201 convention).
            self.journal.append(
                "sweep-migration-snapshot-restore",
                story_key=MIGRATE_KEY,
                outcome="restored",
                ledger=str(ledger),
            )

    def _finish_migration_commit(
        self,
        task: StoryTask,
        baseline: str,
        manifest: list[dict[str, Any]],
        rewrite: str,
    ) -> bool:
        """Run the idempotent publication tail; return whether DONE was earned."""
        ledger = self.workspace.paths.deferred_work
        try:
            live = deferredwork.read_for_write(ledger)
        except (deferredwork.LedgerReadError, OSError):
            self._migration_evidence_failure(task, "live ledger cannot be verified for publication")
        if live != rewrite:
            self._migration_evidence_failure(task, "live ledger differs from accepted rewrite")
        had_doubt = self.state.sweep_ledger_in_doubt
        if not had_doubt:
            # Claim the next doubt before entering the helper: its refusal arm
            # persists the run flag internally, so a host death immediately
            # after that save must not strand an apparently inherited doubt.
            task.migration_ledger_doubt_owned = True
            self._save()
        outcome = self._commit_ledger(
            "chore(sweep): migrate legacy deferred-work entries to DW format",
            path=self.workspace.paths.deferred_work,
            family="ledger",
            accepted_text=rewrite,
            accepted_baseline_text=baseline,
            accepted_baseline_commit=task.baseline_commit,
        )
        if task.migration_ledger_doubt_owned and not self.state.sweep_ledger_in_doubt:
            # A Git-only unavailable outcome arms no ledger doubt. Retire the
            # provisional claim so it can never clear a later phase's evidence.
            task.migration_ledger_doubt_owned = False
            self._save()
        if outcome in ("refused", "unavailable"):
            # Returning would let Engine._run_inner stamp the whole run finished,
            # which makes the public resume command refuse the durable COMMITTING
            # task. Use the existing crash/resume channel; the helper's journal
            # row retains the specific refusal/unavailable diagnosis.
            raise RuntimeError(f"migration ledger publication {outcome}")
        if outcome == "clean":
            try:
                confirmed = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError):
                self._migration_evidence_failure(
                    task, "clean publication cannot confirm the accepted rewrite"
                )
            if confirmed != rewrite:
                self._migration_evidence_failure(
                    task, "clean publication no longer contains the accepted rewrite"
                )
        if task.migration_ledger_doubt_owned:
            task.migration_ledger_doubt_owned = False
            self.state.sweep_ledger_in_doubt = False
            self._ledger_doubt_inherited = False
        # DW-317: the completion's identity, its journal payload, and the
        # pending-delivery latch become durable in the SAME save that records
        # DONE, so a host death before the notifications land leaves a latch the
        # next resume replays instead of a finished task that owes nothing. A
        # fresh id per completion: a later re-migration is a distinct event.
        post = deferredwork.parse_ledger(rewrite)
        task.migration_delivery_id = uuid.uuid4().hex
        task.migration_delivery_counts = {
            "converted": len(manifest),
            "entries_now": len(post),
            "open_now": sum(1 for entry in post if entry.open),
        }
        task.migration_delivery_pending = True
        advance(task, Phase.DONE)
        self._save()
        self._deliver_migration_completion(task, replay=False)
        return True

    def _deliver_migration_completion(self, task: StoryTask, *, replay: bool) -> None:
        """Deliver a DONE migration's completion notifications at least once.

        Order is row -> emit -> clear latch, so a process or host-process death
        at any point degrades to a re-emit, never a loss: the ``sweep-migrated``
        row is idempotent on the delivery id (appended only if no row carries it
        yet), while ``post_migrate`` may fire again with the same
        ``ctx.delivery_id`` and says so. A power loss is not covered: the journal
        append is not fsynced while ``_save`` is, so the latch-clear save can
        outlive an unsynced row. The replay reads only persisted task fields — no migrate-*
        records — so hosts without dir-fd recovery (DW-315) replay too.

        ``replay=False`` is the first delivery of a just-minted id, which no
        journal row can carry yet; only a resume replay scans the journal, so
        the live completion path gains no new journal read.
        """
        delivery_id = task.migration_delivery_id
        counts = task.migration_delivery_counts or {}
        already = replay and any(
            record.get("kind") == "sweep-migrated" and record.get("delivery_id") == delivery_id
            for record in self.journal.entries()
        )
        if not already:
            self.journal.append(
                "sweep-migrated",
                converted=counts.get("converted", 0),
                entries_now=counts.get("entries_now", 0),
                open_now=counts.get("open_now", 0),
                delivery_id=delivery_id,
            )
        self._emit("post_migrate", task, delivery_id=delivery_id)
        task.migration_delivery_pending = False
        self._save()

    def _migration_input_is_current(self, expected: str) -> bool:
        """Whether the authoritative ledger still equals this cycle's input."""
        try:
            return deferredwork.read_for_write(self.workspace.paths.deferred_work) == expected
        except (deferredwork.LedgerReadError, OSError):
            return False

    def _retire_migration_dispatch_authority(
        self,
        task: StoryTask,
        *,
        refund_attempt: bool,
    ) -> NoReturn:
        """Persist no-launch authority, then retire records where dir-fd allows.

        With dir-fd anchoring the records are removed best-effort; without it
        (DW-315) they are left in place. A cleanup fault is intentionally allowed
        to propagate only after the durable state says PENDING with no baseline
        or current-format marker. Thus leftover files are inert evidence, never
        recovery authority.
        """
        task.phase = Phase.PENDING
        task.baseline_commit = None
        task.baseline_untracked = None
        task.migration_recovery_format = 0
        if refund_attempt and task.attempt > 0:
            task.attempt -= 1
        self._save()
        self._retire_migration_records()
        raise RuntimeError("migration ledger changed before adapter launch")

    def _retire_migration_records(self) -> None:
        """Remove the four migrate-* recovery records, on dir-fd hosts only.

        Callers persist the state that denies the records authority FIRST — a
        PENDING task with no baseline or current-format marker, or a DONE one —
        and unlink after, so a cleanup fault that propagates from here leaves
        inert evidence, never recovery authority.

        DW-315: fallback hosts never unlink a record by an unbound name, so they
        skip retirement. The leftovers are inert there — fallback recovery
        escalates before it reads any record — and the durable state the caller
        wrote already denies them authority.
        """
        if not DIR_FD_ANCHORED_WRITES:
            return
        for name in (
            _MIGRATE_BASELINE_RECORD,
            _MIGRATE_MANIFEST_RECORD,
            _MIGRATE_REWRITE_RECORD,
            _MIGRATE_RESULT_RECORD,
        ):
            self._remove_migration_record(self.run_dir / name)

    def _refuse_dirty_migration_input(self, task: StoryTask) -> None:
        """DW-437: pause before dispatch when the migration input is a TRACKED
        ledger that differs from its committed blob.

        `verify.commit_path_bound` binds the migration's publication to that
        committed blob, so an accepted rewrite of a dirty input fails with
        `migration ledger publication unavailable` only after a session has been
        spent on it. Reached by a DW-429 kept rival or an operator's uncommitted
        edit. An untracked ledger, or one proven outside the repo (`_ledger_rel`
        → `(None, None)`), has no committed blob to bind and is never refused.

        A probe fault — `_ledger_rel` failing, or `verify.GitError`/`OSError`
        from either probe — refuses too, naming the fault: an unknown state is
        never assumed clean.

        The refusal mirrors the duplicate-id one in :meth:`_ensure_migration`
        exactly (its invariant comment is the doctrine): PAUSE_STORY_GATE, the
        task stays PENDING and owns no baseline, and no session is dispatched.
        The remedy is to commit the ledger and resume, never done on the
        operator's behalf.
        """
        ledger = self.workspace.paths.deferred_work
        root = self.workspace.root
        rel, fault = self._ledger_rel()
        if rel is None and fault is None:
            return  # proven external: no revision of this repo can name it
        dirty = False
        if rel is not None:
            try:
                dirty = verify.path_tracked(root, rel) and not verify.path_clean(root, rel)
            except (verify.GitError, OSError) as e:
                fault = e
        if fault is None and not dirty:
            return
        if fault is not None:
            error = f"{type(fault).__name__}: {fault}"
            reason = (
                f"could not tell whether {ledger.name} differs from its committed "
                f"version ({error}), and a dirty tracked ledger's accepted migration "
                "could not be published; fix the fault, make sure the ledger is "
                "COMMITTED, then resume"
            )
            # `refuse_cause` is a closed slug (`dirty` | `probe-fault`), because
            # `error` is scrubbed from dumps and would otherwise be the only
            # thing telling a probe fault from a dirty ledger (DW-201 convention).
            self.journal.append(
                "migrate-ledger-dirty",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
                refuse_cause="probe-fault",
                error=error,
            )
        else:
            reason = (
                f"{ledger.name} differs from its committed version, so an accepted "
                "migration of it could not be published (publication is bound to the "
                "committed ledger); COMMIT the ledger, then resume"
            )
            self.journal.append(
                "migrate-ledger-dirty",
                story_key=MIGRATE_KEY,
                ledger=str(ledger),
                refuse_cause="dirty",
            )
        # Saved before the notify (DW-632), so a host loss inside a slow notify
        # command cannot leave the stale baseline on disk.
        task.baseline_commit = None
        task.baseline_untracked = None
        self._save()
        gates.notify(
            self.policy,
            self.run_dir,
            f"migration refused: {ledger.name}",
            f"{reason} — then `bmad-loop resume {self.state.run_id}`",
        )
        raise RunPaused(reason, PAUSE_STORY_GATE, MIGRATE_KEY)

    def _complete_empty_migration(self, task: StoryTask) -> None:
        """DW-440: the migration input holds no legacy entries, so there is
        nothing to convert — a completed no-op, not a session.

        Reached by a re-armed (`runs.rearm_escalation` → PENDING, marker kept)
        format-1 task over a non-legacy ledger, and by other restart paths. The
        task retires its recovery marker and baseline, clears both escalation
        latches, and goes PENDING → DONE through `advance()`; DONE sits outside
        `migration_resume`, so later resumes never re-enter the migration.
        Persisted first, then the migrate-* records are unlinked, as
        :meth:`_retire_migration_dispatch_authority` does. No `sweep-migrated`
        row, no `post_migrate`, and no delivery latch: nothing was converted.
        """
        task.migration_recovery_format = 0
        task.baseline_commit = None
        task.baseline_untracked = None
        task.migration_ledger_rival = False
        task.migration_commit_escalated = False
        advance(task, Phase.DONE)
        self.journal.append("migrate-empty-manifest", story_key=MIGRATE_KEY)
        self._save()
        self._retire_migration_records()

    def _ensure_migration(self, text: str) -> None:
        """Pre-DW-format ledger content (older BMAD-method projects) blocks a
        sweep: open_ids() cannot see it and mark_done() cannot flip it. One
        LLM session rewrites the legacy items into canonical DW entries; the
        orchestrator pins exactly what to convert (a manifest from
        parse_legacy), validates the rewrite deterministically, and restores
        the original ledger before any retry."""
        ledger = self.workspace.paths.deferred_work
        task = self.state.tasks.get(MIGRATE_KEY)
        # Whether this leg resumes an existing task: its carry-on arms (the
        # COMMITTING tail, an accepted TRIAGE_VERIFY rewrite) keep counting the
        # same attempt, and any arm that reaches a new dispatch below zeroes
        # `restart_worked_s` there.
        resumed = task is not None
        if task is not None:
            self._work_clock_open(task, restart=False)
        if task is None:
            task = StoryTask(story_key=MIGRATE_KEY, epic=0)
            self.state.tasks[MIGRATE_KEY] = task
            self._work_clock_open(task, restart=True)
        elif (
            task.phase == Phase.PENDING
            and task.migration_recovery_format == _MIGRATION_RECOVERY_FORMAT
            and task.baseline_commit is not None
        ):
            # A host can die after the recovery marker and baseline are durable
            # but before the manifest is published or a session is dispatched.
            # PENDING proves no attempt-owned rewrite exists, so retire that
            # interrupted attempt's rollback authority before stamping the
            # current (possibly operator-repaired) HEAD below.
            task.baseline_commit = None
            task.baseline_untracked = None
            self._save()
        elif task.phase == Phase.COMMITTING:
            if task.migration_recovery_format != _MIGRATION_RECOVERY_FORMAT:
                self._migration_evidence_failure(task, "commit tail has no recovery marker")
            baseline, manifest = self._migration_baseline_and_manifest(task)
            rewrite = self._migration_record_text(
                task, self.run_dir / _MIGRATE_REWRITE_RECORD, "rewrite"
            )
            assert rewrite is not None
            self._migration_result_evidence(task, baseline, manifest, rewrite)
            self._finish_migration_commit(task, baseline, manifest, rewrite)
            return
        elif task.phase == Phase.TRIAGE_VERIFY and task.migration_recovery_format not in (
            0,
            _MIGRATION_RECOVERY_FORMAT,
        ):
            self._migration_evidence_failure(task, "unknown migration recovery marker")
        elif (
            task.phase == Phase.TRIAGE_VERIFY
            and task.migration_recovery_format == _MIGRATION_RECOVERY_FORMAT
        ):
            baseline, manifest = self._migration_baseline_and_manifest(task)
            rewrite = self._migration_record_text(
                task,
                self.run_dir / _MIGRATE_REWRITE_RECORD,
                "rewrite",
                optional=True,
            )
            if rewrite is not None:
                raw_result = self._migration_record_text(
                    task,
                    self.run_dir / _MIGRATE_RESULT_RECORD,
                    "result",
                    optional=True,
                )
                if raw_result is not None:
                    self._migration_result_evidence(task, baseline, manifest, rewrite)
                    advance(task, Phase.COMMITTING)
                    self._save()
                    self._finish_migration_commit(task, baseline, manifest, rewrite)
                    return
                # Validation completed and the accepted rewrite became durable,
                # but result publication did not. Put the accepted legacy input
                # back before redispatching; no stale rewrite is ever consumed by
                # the replacement TRIAGE_RUNNING session.
                self._restore_accepted_migration(task, baseline, rewrite)
                text = baseline
                task.phase = Phase.PENDING
                task.baseline_commit = None
                task.baseline_untracked = None
                self._save()
            elif task.migration_rewrite_rejected:
                # DW-436: validation REJECTED this attempt's rewrite, so no
                # rewrite record was ever owed; the retry leg was interrupted
                # (crash, #340 snapshot pause, `safe_reset` preflight pause)
                # before its restore finished. Restore the durable snapshot and
                # redispatch exactly as the marked TRIAGE_RUNNING arm below does
                # (DW-430: clear the baseline so the redispatch re-stamps HEAD).
                text = self._restore_running_migration_baseline(task)
                # The latch precedes the leg's attempt cap, so honour the cap
                # here, restore-then-cap like the uninterrupted leg.
                if task.attempt >= self.policy.sweep.max_migration_attempts:
                    self._escalate(
                        task,
                        # The latch is set on every rejection, a session
                        # failure included, so this reason names no cause (#752).
                        "migration retry interrupted: the retry leg was interrupted "
                        f"after rejecting attempt {task.attempt} of "
                        f"{self.policy.sweep.max_migration_attempts}",
                    )
                task.phase = Phase.PENDING  # deliberate reset, not a normal transition
                task.baseline_commit = None
                task.baseline_untracked = None
                task.migration_rewrite_rejected = False
                self._save()
            else:
                # Once a current-format task reaches TRIAGE_VERIFY the accepted
                # rewrite is required evidence. Treat a publication failure or
                # crash before that record as corruption; only an unmarked
                # pre-upgrade task may use reset-and-reread recovery. The
                # DW-436 latch above is the one exception: it is written only
                # after a rejection, which owes no record.
                self._migration_evidence_failure(task, "missing accepted rewrite record")
        elif task.phase == Phase.TRIAGE_RUNNING and task.migration_recovery_format != 0:
            text = self._restore_running_migration_baseline(task)
            task.phase = Phase.PENDING  # deliberate reset, not a normal transition
            # DW-430: the redispatch re-stamps the current HEAD, as the
            # TRIAGE_VERIFY restore above does. Keeping the pre-crash baseline
            # would let a later failed attempt's reset rewind commits made
            # between the crash and this resume.
            task.baseline_commit = None
            task.baseline_untracked = None
            self._save()
        elif task.phase != Phase.PENDING:
            # resumed mid-migration or retrying after an escalation: restart
            self.journal.append("resume-restart", story_key=MIGRATE_KEY, phase=str(task.phase))
            # DW-429: read before ESCALATED clears below. The latest escalation
            # refused a readable rival ledger, so the reset must put that rival
            # back and let it become the migration input, not erase it.
            keep_ledger = task.phase == Phase.ESCALATED and task.migration_ledger_rival
            dirty = bool(task.baseline_commit) and not verify.worktree_clean(
                self.workspace.root, project=self.workspace.paths.project
            )
            if dirty:
                # DW-427/428: refused BEFORE the ESCALATED mutations below, so
                # a re-pause persists none of them.
                self._refuse_advanced_migration_head(task)
            # DW-439: read-only too, so it also sits above the mutations, and
            # its anchor probe must see the escalated attempt's baseline, which
            # the stale-baseline clear below would erase.
            snapshot_plan: tuple[str, str | None, bool] | None = None
            if (
                task.phase == Phase.ESCALATED
                and task.migration_recovery_format == _MIGRATION_RECOVERY_FORMAT
                and not keep_ledger
            ):
                snapshot_plan = self._escalated_snapshot_plan(task)
            # A clean tree over a moved HEAD is the refusal's remedy applied:
            # re-stamp the baseline there, never keep the stale one (DW-430).
            stale_baseline = (
                bool(task.baseline_commit) and not dirty and self._migration_head_advanced(task)
            )
            if task.phase == Phase.ESCALATED:
                task.attempt = 0  # the human resumed deliberately; fresh budget
                task.dev_usage_relaunches = 0  # refunds never exceed attempt (#959)
                _rearm_generation(task)  # ...and into a fresh session-id namespace
                task.migration_commit_escalated = False
            if dirty:
                # a session died mid-rewrite; restore our ledger (or keep the rival)
                self._migration_reset(task, keep_ledger=keep_ledger)
                # REPAIR/WRITE (DW-146): the restored text this migration grades.
                text = deferredwork.read_for_write(ledger) or ""
            if snapshot_plan is not None:
                snapshot, observed, restore = snapshot_plan
                if restore:
                    # After the reset: only text the reset cannot republish
                    # reaches here, so the reset window is part of the CAS. And
                    # BEFORE the stale-baseline clear: a re-pause must keep the
                    # baseline the next plan's anchor probe needs.
                    self._restore_escalated_snapshot(task, snapshot, observed)
                text = snapshot
            if stale_baseline:  # implies a clean tree
                task.baseline_commit = None
                task.baseline_untracked = None
            task.migration_ledger_rival = False  # leaving ESCALATED consumes the latch
            task.migration_rewrite_rejected = False  # and this attempt's rejection
            task.migration_uncharged_rewrite = None  # and its uncharged pause (DW-646)
            task.phase = Phase.PENDING  # deliberate reset, not a normal transition
        # DW-437/DW-440: two pre-dispatch guards, AFTER the whole entry chain so
        # they cover every path that reaches dispatch (fresh, PENDING-with-marker,
        # the ESCALATED/format-0 restart including a `keep_ledger` rival, and the
        # TRIAGE_RUNNING/TRIAGE_VERIFY restores), and ABOVE the duplicate-id guard
        # and the baseline stamp for the invariant spelled out below. Dirty first:
        # an empty manifest over a dirty ledger must pause re-askably, never go
        # DONE and let a plain resume triage into the same publication failure.
        self._refuse_dirty_migration_input(task)
        manifest = self._migration_manifest(text)
        # A no-op migration skips the duplicate-id refusal below: no rewrite
        # happens, so the ledger reaches the cycle exactly as an ordinary
        # non-legacy sweep's does. Nothing downstream refuses it there; a close
        # on a duplicated id is journaled `deferred-close-duplicate-id` (#286).
        if not manifest:
            self._complete_empty_migration(task)
            return
        # **The invariant: a refusal that dispatches nothing leaves this task
        # owning NO baseline.** It takes both halves below. Sitting above the
        # stamp keeps a fresh entry from taking one; clearing handles the entry
        # that arrives already holding one, which the resume-after-escalation
        # branch above does. Either way the next resume re-stamps the repaired
        # HEAD. Leave a baseline behind and it names the PRE-repair tree: the
        # operator renumbers and resumes, and when that migration session
        # env-faults, the next resume's `_safe_reset` rewinds to that stale
        # baseline — destroying the repair and any commits beside it, and
        # landing back on this same pause. Safe to clear because nothing of
        # ours is outstanding here: no session has run, and the branch above
        # has already restored the tree if a previous one died mid-rewrite.
        # This still sits BELOW that branch, because the ledger it reads must
        # be the restored one.
        #
        # Refused BEFORE a rewrite is dispatched, not after one is graded (#519).
        # A ledger where one id names two entries is corrupt in a way the format
        # cannot express, and there is no automatic outcome that is right: this
        # mode is required to keep pre-existing entries byte-identical, so the
        # only rewrite that preserves the pair trips `duplicate DW ids` in
        # validate_migration, and the only rewrite that passes is a collapse
        # that drops one twin's `gate:` silently. Grading the collapse instead
        # cannot be made safe — a snapshot keyed by id describes a merged entry
        # that never existed, and each half hardened on its own opens the next
        # cross-product. So a human renumbers, which is the call
        # `_apply_deferred_closes` already makes on a duplicate id (#286).
        # Paused rather than ESCALATED, and the task stays PENDING on purpose:
        # that is what makes the refusal re-askable the way `_refuse_gated_story`
        # is. The operator renumbers the ids and resumes, and this re-reads the
        # ledger and lets the migration run — an ESCALATED task would also spend
        # the migration attempt budget on a rewrite that never happened.
        #
        # PAUSE_STORY_GATE, NOT PAUSE_ESCALATION, and the pairing is the point:
        # the stage picks the recovery UI, and every escalation action
        # (`runs.rearm_story`, the TUI's Resolve) requires the task to be
        # Phase.ESCALATED, which this one deliberately is not — so an escalation
        # stage here would offer the operator only actions that must fail. The
        # gate stage routes to a viewer whose single action is "resume", which
        # is the whole remedy once the ids are renumbered. `_refuse_gated_story`
        # already pauses this way with a task that is not escalated: same
        # contract — the deferred-work ledger blocks the run, a human edits it,
        # the resume re-reads it.
        dupes = duplicate_ids(deferredwork.parse_ledger(text))
        if dupes:
            reason = (
                f"{ledger.name} carries duplicate DW ids: {', '.join(dupes)} — one id "
                "names more than one entry, so no migration of it can both preserve "
                "the entries and produce a valid ledger; renumber or merge them by "
                "hand and COMMIT the fix, then resume"
            )
            self.journal.append("migrate-duplicate-ids", story_key=MIGRATE_KEY, dw_ids=list(dupes))
            # Cleared and saved before the notify (DW-632): a host loss inside a
            # slow notify command must not leave the stale baseline on disk.
            task.baseline_commit = None
            task.baseline_untracked = None
            self._save()
            gates.notify(
                self.policy,
                self.run_dir,
                f"migration refused: {ledger.name}",
                f"{reason} — then `bmad-loop resume {self.state.run_id}`",
            )
            raise RunPaused(reason, PAUSE_STORY_GATE, MIGRATE_KEY)

        if not task.baseline_commit:
            # `self.workspace.root`, which is `paths.repo_root` — the same anchor the
            # dev writer (`Engine._dev_phase`), the re-arm writer
            # (`runs.rearm_escalation`) and every proof-of-work probe in
            # `verify._verify_shared_gates` use. Under the `repo_root` override it is
            # NOT `paths.project`, and a baseline stamped in one tree and measured in
            # the other names a commit the measuring repo has never heard of (#716).
            task.baseline_commit = verify.rev_parse_head(self.workspace.root)
            task.baseline_untracked = sorted(verify.untracked_files(self.workspace.root))

        pre_canonical = snapshot_canonical(text)
        manifest_path = self.run_dir / _MIGRATE_MANIFEST_RECORD
        confine_root = _project_of_run_dir(self.run_dir)
        # Bind the recovery records to the same authoritative input `_loop`
        # supplied.  This reread is deliberately immediately before the first
        # publication and outside the ledger lock: records and Git work must
        # never occur while that short file-I/O lock is held.
        if not self._migration_input_is_current(text):
            self._retire_migration_dispatch_authority(task, refund_attempt=False)
        try:
            atomic_write_text_confined(
                self.run_dir / _MIGRATE_BASELINE_RECORD,
                text,
                confine_root=confine_root,
            )
            task.migration_recovery_format = _MIGRATION_RECOVERY_FORMAT
            self._save()
            # A replacement attempt must not inherit validation/result authority
            # from the attempt it is replacing. Phase alone then makes a stale
            # rewrite impossible to consume after a TRIAGE_RUNNING crash.
            self._remove_migration_record(self.run_dir / _MIGRATE_REWRITE_RECORD)
            self._remove_migration_record(self.run_dir / _MIGRATE_RESULT_RECORD)
            atomic_write_text_confined(
                manifest_path,
                json.dumps(manifest, indent=2),
                confine_root=confine_root,
            )
        except OSError:
            # No child was dispatched, therefore no attempt-owned work exists.
            # The next resume must stamp the then-current (possibly repaired)
            # HEAD instead of retaining authority over the pre-repair tree.
            task.baseline_commit = None
            task.baseline_untracked = None
            self._save()
            raise

        # A writer may have landed after the first comparison or either durable
        # record write.  Refuse before claiming TRIAGE_RUNNING ownership.
        if not self._migration_input_is_current(text):
            self._retire_migration_dispatch_authority(task, refund_attempt=False)

        if resumed:
            # A resumed task dispatches a new leg (a restore, a restart after an
            # escalation, a re-armed PENDING task): the work starts over, and
            # `worked_s` keeps every earlier attempt. Re-opened, not just
            # restarted: a save the restart arm made while the task was still
            # ESCALATED (terminal) closed the clock the entry opened.
            self._work_clock_open(task, restart=True)
        feedback: Path | None = None
        while True:
            task.attempt += 1
            advance(task, Phase.TRIAGE_RUNNING)
            task.migration_rewrite_rejected = False  # DW-436: a new attempt, no rejection
            task.migration_uncharged_rewrite = None  # DW-646: nor its uncharged pause
            self._save()
            launch_floor_ns = time.time_ns()
            result = self._run_session(
                task,
                role="triage",
                prompt=self._migrate_prompt(manifest_path, feedback),
                seq=task.attempt,
                session_stage="pre_migrate_session",
                prelaunch_validator=lambda: (
                    None
                    if self._migration_input_is_current(text)
                    else self._retire_migration_dispatch_authority(task, refund_attempt=True)
                ),
            )
            advance(task, Phase.TRIAGE_VERIFY)
            self._save()
            critical_reason = critical_session_reason("migration", result.result_json)
            if critical_reason is not None:
                self._escalate(task, critical_reason)
            # Split so ABSENCE survives: `new_text` stays `str` for
            # `validate_migration`, while `rewrite` keeps the difference between
            # "the session emptied the ledger" and "the session deleted it". On
            # an untracked ledger the restore below has no blob to anchor on and
            # this rejected rewrite — the exact text this attempt graded — is the
            # anchor instead, so flattening `None` to `""` here would make the
            # deleted-ledger case indistinguishable from a rival's empty write.
            # REPAIR/WRITE (DW-146), absence preserved: `None` is the restore
            # anchor's "the session deleted it", distinct from an empty write.
            rewrite = deferredwork.read_for_write(ledger)
            new_text = rewrite if rewrite is not None else ""
            diagnostic: dict[str, Any] | None = None
            if result.status != "completed":
                errors = [session_failure_reason("migration", result)]
                diagnostic = self._session_failure_diagnostic(
                    task,
                    launch_floor_ns,
                    lambda doc: validate_migration(doc, manifest, pre_canonical, new_text),
                )
            else:
                errors = validate_migration(result.result_json, manifest, pre_canonical, new_text)
            self.journal.append(
                "migrate-decision",
                attempt=task.attempt,
                session_status=result.status,
                ok=not errors,
                errors=errors,
                env_fault=result.env_fault,
                parked=result.parked,
                produced_work=result.produced_work,
                hook_channel_silent=result.hook_channel_silent,
                diagnostic=diagnostic,
            )
            if result.status != "completed" and result.env_fault:
                # The migration session's CLI lost its API connection (#194): it did
                # no rewrite work, so pause (the ESCALATED-resume above resets
                # task.attempt to 0 — fresh budget) instead of charging a migration
                # attempt. Escalate BEFORE the _safe_reset/attempt-cap path; that
                # resume also restores the ledger if the worktree is dirty.
                self._pause_uncharged_migration(
                    task,
                    env_fault_pause_reason("migration", result) + _diagnostic_suffix(diagnostic),
                    rewrite,
                    usage_limit_pause(result),
                )
            if result.status != "completed" and result.parked:
                # Parked on a human prompt (DW-348/DW-350): the stall nudge was
                # withheld, so no rewrite ran — pause (fresh budget on resume)
                # rather than charge a migration attempt, like the env-fault arm.
                self._pause_uncharged_migration(
                    task,
                    parked_pause_reason("migration", result) + _diagnostic_suffix(diagnostic),
                    rewrite,
                    usage_limit_pause(result),
                )
            if result.status != "completed" and not result.produced_work:
                # Never did anything (#727): plain-adapter roles never arm the stall
                # gate, so a prompt-blocked session waits out the timeout with
                # `parked` unset and this is its only route to a pause. Fresh budget
                # on resume, as for env_fault and parked, which outrank it.
                self._pause_uncharged_migration(
                    task,
                    no_work_pause_reason("migration", result) + _diagnostic_suffix(diagnostic),
                    rewrite,
                    None,
                )
            if result.status != "completed" and result.hook_channel_silent:
                # No hook event of any kind reached this attempt (#752): the relay
                # is unregistered, untrusted or env-less, so the session's outcome
                # was never observable. Pause uncharged (fresh budget on resume, as
                # for the arms above) instead of spending the cap on a channel
                # fault; the result.json is never read as a completion here.
                self._pause_uncharged_migration(
                    task,
                    hook_channel_silent_pause_reason("migration", result)
                    + _diagnostic_suffix(diagnostic),
                    rewrite,
                    None,
                )
            if not errors:
                # This record is the durable proof that validation accepted the
                # exact ledger text. It precedes result publication so a refused
                # result write resumes by restoring this known rewrite and
                # redispatching, never by treating the task as complete.
                atomic_write_text_confined(
                    self.run_dir / _MIGRATE_REWRITE_RECORD,
                    new_text,
                    confine_root=confine_root,
                )
                atomic_write_text_confined(
                    self.run_dir / _MIGRATE_RESULT_RECORD,
                    json.dumps(result.result_json, indent=2),
                    confine_root=confine_root,
                )
                if not DIR_FD_ANCHORED_WRITES:
                    # DW-315, fail closed after interruption: this arm has no
                    # bound-parent record reader, because the recorded DW-315
                    # decision chose fail-closed over porting one (e.g. via
                    # `win32_at`). Every resume that would read the records
                    # escalates instead, so they are inert evidence here. This
                    # same attempt's in-memory values were validated above by
                    # `validate_migration`; commit those.
                    advance(task, Phase.COMMITTING)
                    self._save()
                    self._finish_migration_commit(task, text, manifest, new_text)
                    return
                # Re-open the complete durable evidence set before granting the
                # COMMITTING boundary. The local values above were validated
                # before publication; only these run-owned records survive a
                # crash and therefore only they may authorize commit replay.
                durable_baseline, durable_manifest = self._migration_baseline_and_manifest(task)
                durable_rewrite = self._migration_record_text(
                    task, self.run_dir / _MIGRATE_REWRITE_RECORD, "rewrite"
                )
                assert durable_rewrite is not None
                self._migration_result_evidence(
                    task,
                    durable_baseline,
                    durable_manifest,
                    durable_rewrite,
                )
                advance(task, Phase.COMMITTING)
                self._save()
                self._finish_migration_commit(
                    task,
                    durable_baseline,
                    durable_manifest,
                    durable_rewrite,
                )
                return
            # DW-436: latch the rejection durably BEFORE any refusal, pause or
            # reset below can interrupt this leg. A resume in TRIAGE_VERIFY with
            # no rewrite record then restores the snapshot and redispatches
            # instead of reading the missing record as corruption.
            task.migration_rewrite_rejected = True
            self._save()
            # never re-prompt over a half-broken rewrite; the baseline reset
            # covers tracked files, the explicit write covers an untracked
            # ledger that `git reset` cannot restore. Never over a HEAD that
            # moved past the baseline: the reset would rewind it (DW-427/428).
            self._refuse_advanced_migration_head(task)
            self._migration_reset(task)
            # The WRITE anchor derives from the committed blob, never from an
            # observation of the tree taken after the very reset it would attest
            # to: a rival writing a tracked ledger inside that window would BE
            # the observation, and this restore would overwrite it (#735). Probed
            # BEFORE the lock — it spawns git, and `ledger_lock` may cover file
            # I/O only, which no reset window can (#286). A ledger git does not
            # own has no blob to anchor on, and `reset --hard` cannot have
            # touched it either, so there the anchor is the rejected rewrite this
            # attempt actually graded — down to `None == None` when the session
            # deleted the ledger outright. No anchor at all withholds the write.
            anchor, committed = self._ledger_baseline_text(task)
            expected = committed if committed is not None else rewrite
            diverged = False
            with deferredwork.ledger_lock(ledger):
                # PURE TEXT ONLY under the hold — `ledger_lock` is not reentrant
                # and every mutator takes it.
                # REPAIR/WRITE (DW-146), absence preserved: this compare-and-set
                # authorizes the restore write below, and `None` is a real answer.
                current = deferredwork.read_for_write(ledger)
                if anchor is _LedgerAnchor.NO_RESET_CONTENT and current == text:
                    # ALREADY the text this restore exists to write, so it is
                    # done and there is nothing to escalate. Reachable without
                    # any rival: a session that atomic-SAVES the ledger replaces
                    # a tracked symlink with a regular file, `reset --hard` puts
                    # the link back, and the external target it cannot reach was
                    # never rewritten — so the ledger is correct while `rewrite`,
                    # read off the regular file, is not what is on disk. Demanding
                    # the anchor here would escalate a finished restore and spend
                    # the attempt budget on it.
                    #
                    # Scoped to NO_RESET_CONTENT deliberately. On a BASELINE
                    # anchor the reset republishes the committed text, so
                    # `current == text` is the ORDINARY post-reset state and
                    # accepting it there would retire the divergence check and
                    # the probe-fault escalation along with it. Only where the
                    # reset restored no text of its own is "already correct"
                    # information the anchor cannot supply.
                    pass
                # Either anchor will do below, unlike the engine's two restores:
                # this site supplies its own text for the no-reset-content case
                # (`rewrite`, which it graded), so `expected` is never the bare
                # `None` that would read a rival's deletion as the reset's work.
                elif anchor is not _LedgerAnchor.NONE and current == expected:
                    ledger.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(ledger, text)
                else:
                    diverged = True
            if diverged:
                # No merge and no silent skip. The comment above is the reason:
                # leaving the rejected rewrite standing IS re-prompting over a
                # half-broken ledger, and the migration input a human must fix is
                # no longer the one this attempt was graded against — the same
                # call `migrate-duplicate-ids` makes about a corrupt ledger.
                # A baseline probe that could not answer lands here too, and
                # deliberately: without an anchor there is no proof the text on
                # disk is the reset's own work rather than somebody's live write,
                # and an unprovable restore is exactly the overwrite this arm
                # exists to refuse. The escalation is the right recovery for both
                # — the resume above resets the attempt budget and re-reads the
                # ledger, which is what a rival-corrupted migration input needs.
                # Journaled outside the hold; `_escalate` raises.
                self.journal.append(
                    "sweep-migration-restore-diverged",
                    story_key=MIGRATE_KEY,
                    ledger=str(ledger),
                )
                self._escalate(
                    task,
                    "the ledger changed underneath the failed migration attempt — "
                    "re-run the sweep",
                    # DW-429: only a readable mismatch is a rival worth keeping;
                    # an anchor-less probe keeps today's reset-on-restart.
                    ledger_rival=anchor is not _LedgerAnchor.NONE,
                )
            if task.attempt >= self.policy.sweep.max_migration_attempts:
                self._escalate(task, _cap_reason("migration", result, errors, task, diagnostic))
            if result.status == "completed":
                # A non-completed attempt never had its output validated (#752):
                # the skill reads --feedback as validation errors to fix exactly,
                # so it keeps the prior feedback instead of a misleading one.
                feedback = self._write_feedback(
                    task,
                    "The legacy-ledger migration failed deterministic validation:\n- "
                    + "\n- ".join(errors),
                )

    def _session_failure_diagnostic(
        self,
        task: StoryTask,
        launch_floor_ns: int,
        validate: Callable[[dict[str, Any]], list[str]],
    ) -> dict[str, Any]:
        """Observe what a NON-completed triage/migration session left behind (#752):
        its ``result.json`` and the hook events of THIS attempt. Diagnosis only —
        a valid artifact here is never a completion (sessions complete on Stop or
        window death alone), and nothing in it changes the attempt's routing.

        ``artifact``: ``missing`` | ``malformed`` (``artifact_error`` names the parse
        or validation failure, bounded) | ``valid`` | ``unreadable: <reason>``.
        ``validate`` is the leg's own completed-path validator, handed the parsed
        document read-only.

        ``hook_events``: ``none`` | ``session-start-without-stop`` | ``stop`` |
        ``no-session-start-or-stop`` | ``unreadable: <reason>`` |
        ``n/a (<observation> observation)`` for a triage adapter that does not
        observe through hooks and so writes no events to count. Counted over both
        the out-of-tree channel and the legacy in-tree ``<run_dir>/events`` through
        ``signals.is_session_event`` — this attempt's session id and launch floor,
        so an earlier healthy attempt's events cannot mask this failure.
        ``hook_events``, ``hook_event_kinds`` and ``hook_event_count`` cover only the
        events ``signals.attribute_events`` admits as the launched session's (#767);
        ``hook_foreign_ids`` counts the nested-CLI session ids it dropped, and
        ``hook_foreign_idless`` the id-less events it dropped — only a trusted
        relay-side lineage ``mismatch`` drops those (DW-507).

        ``hint``, present only when ``hook_events`` is ``none`` on a Codex
        (``codex-hooks-json``) profile: a session attached to a shared app-server
        daemon runs its hooks without the window's BMAD_LOOP_* env, so the relay
        drops every event and the skill finds no sweep mode.

        Observation degrades, never raises: this runs on a failure path that must
        still reach its retry/escalation decision."""
        # The id `_run_session` just minted for this attempt: the sweep dispatches
        # both legs as role "triage" with no label.
        task_id = triage_attempt_id(task)
        diagnostic: dict[str, Any] = {"task_id": task_id}
        # The adapter's own read-back location, which it clears at launch, so a
        # document there was written during this attempt.
        try:
            doc = load_result_document(self.run_dir / "tasks", task_id)
        except OSError as exc:
            diagnostic["artifact"] = f"unreadable: {_bounded(str(exc))}"
        except (ValueError, RecursionError) as exc:
            diagnostic["artifact"] = "malformed"
            diagnostic["artifact_error"] = _bounded(f"{type(exc).__name__}: {exc}")
        else:
            if doc is None:
                diagnostic["artifact"] = "missing"
            else:
                try:
                    errors = validate(doc)
                except Exception as exc:  # observation degrades; see docstring
                    diagnostic["artifact"] = (
                        f"unreadable: validator raised {_bounded(f'{type(exc).__name__}: {exc}')}"
                    )
                else:
                    if errors:
                        diagnostic["artifact"] = "malformed"
                        diagnostic["artifact_error"] = _bounded("; ".join(errors))
                    else:
                        diagnostic["artifact"] = "valid"
        # An adapter that does not observe through hooks (opencode-http's SSE)
        # never writes either event channel, so an empty scan is no evidence about
        # it; `none` would send its operator debugging a relay it does not use.
        observation = self.adapters["triage"].observation
        if observation != "hook-signal":
            diagnostic["hook_events"] = f"n/a ({observation or 'unknown'} observation)"
            return diagnostic
        try:
            events = session_events(
                events_dir_for(self.paths.project, self.run_dir.name),
                self.run_dir / "events",
                task_id,
                launch_floor_ns,
            )
        except Exception as exc:  # observation degrades; see docstring
            diagnostic["hook_events"] = f"unreadable: {_bounded(f'{type(exc).__name__}: {exc}')}"
        else:
            # The replay wait_for_completion applied live: a nested CLI's Stop
            # did not end this session, so it must not read as "stop" here.
            admitted, foreign = attribute_events(events)
            kinds = {event.event for event in admitted}
            diagnostic["hook_events"] = _hook_verdict(kinds)
            hooks = getattr(getattr(self.adapters["triage"], "profile", None), "hooks", None)
            if not kinds and getattr(hooks, "dialect", None) == "codex-hooks-json":
                diagnostic["hint"] = DAEMON_ENV_HINT
            diagnostic["hook_event_kinds"] = sorted(kinds)
            diagnostic["hook_event_count"] = len(admitted)
            diagnostic["hook_foreign_ids"] = len(foreign)
            # A trusted lineage (DW-507) also drops id-less nested-CLI events,
            # which add no foreign id; count them so a dropped Stop is visible.
            kept = {id(event) for event in admitted}
            diagnostic["hook_foreign_idless"] = sum(
                1 for event in events if id(event) not in kept and not event.session_id
            )
        return diagnostic

    def _migrate_prompt(self, manifest: Path, feedback: Path | None) -> str:
        prompt = f"/bmad-loop-sweep --migrate {manifest}"
        if feedback is not None:
            prompt += f" --feedback {feedback}"
        return prompt

    # --------------------------------------------------------------- triage

    def _ensure_triage(self, open_now: set[str], cycle: int = 1) -> TriagePlan:
        suffix = "" if cycle == 1 else f"-{cycle}"
        triage_path = self.run_dir / f"triage{suffix}.json"
        triage_key = TRIAGE_KEY + suffix
        selector_cache_mismatch = False
        # `stat()` rather than `is_file()` (DW-224). The convenience method splits
        # by RUNTIME on an OS fault: Python 3.11-3.13 re-raise anything that is not
        # a "this cannot be a file" errno — a `PermissionError` on a path component
        # included — out of a bookkeeping read that runs before a single bundle,
        # while 3.14 swallows it and answers False. The floor is 3.11 and CI runs
        # every version in between, so the explicit call is what makes this degrade
        # UNIFORM instead of version-dependent, and it is the shape
        # `_publish_stranded_close` already proved. Absence — and a path component
        # that is not a directory — stays SILENT and falls through to a fresh triage
        # session, exactly as the old guard's False did; only a real metadata fault
        # earns the row, and it earns the SAME row a failed cache read does.
        try:
            cache_mode = triage_path.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            cache_mode = None
        except OSError as exc:
            self.journal.append("sweep-triage-reload-failed", errors=[f"unreadable: {exc}"])
            cache_mode = None
        if cache_mode is not None and stat.S_ISREG(cache_mode):
            # already validated this run; the ledger has moved since (closes,
            # decisions), so skip the open-set equality re-check. A cache we
            # cannot read or that is not a JSON object degrades to a fresh
            # triage — a truncated file must not crash the whole run.
            try:
                cached = _read_json(triage_path)
            except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
                self.journal.append("sweep-triage-reload-failed", errors=[f"unreadable: {exc}"])
                # DW-263: INVALIDATE before re-triaging. This is the one arm where
                # a VALID plan can be sitting behind a transient fault: the fresh
                # triage's write-back below is best-effort, so a refused overwrite
                # would leave these older bytes in place for the next resume to
                # replay as if they were this cycle's plan — off a ledger that has
                # moved since. Not the metadata-fault arm (it cannot reliably unlink
                # what it cannot stat) and not the validation-failed arm below
                # (those bytes cannot be replayed as a plan at all). A refused
                # unlink degrades the same way the read did: row, then fresh triage.
                try:
                    triage_path.unlink(missing_ok=True)
                except OSError as unlink_exc:
                    self.journal.append(
                        "sweep-triage-cache-unlink-failed",
                        errors=[f"unremovable: {unlink_exc}"],
                    )
                else:
                    self.journal.append("sweep-triage-cache-invalidated")
            else:
                if isinstance(cached, dict):
                    plan, errors = validate_triage(cached, None)
                else:
                    plan, errors = None, [f"not a JSON object: {type(cached).__name__}"]
                if (
                    plan is not None
                    and (self.only_ids is not None or self.min_severity is not None)
                    and plan.open_ids != frozenset(open_now)
                ):
                    selector_cache_mismatch = True
                    plan, errors = None, [
                        "cached selected open_ids no longer match the current selector universe"
                    ]
                if plan is not None:
                    return plan
                self.journal.append("sweep-triage-reload-failed", errors=errors)

        # DW-642: an operator-confirmed adoption of the escalated attempt's own
        # result.json, consumed before the ESCALATED restart below re-arms the
        # attempt/generation the marker names.
        adopted = self._consume_triage_adoption(triage_key, triage_path, open_now)
        if adopted is not None:
            return adopted

        task = self.state.tasks.get(triage_key)
        if task is None:
            task = StoryTask(story_key=triage_key, epic=0)
            self.state.tasks[triage_key] = task
        elif task.phase != Phase.PENDING:
            # resumed mid-triage or retrying after an escalation: restart
            self.journal.append("resume-restart", story_key=triage_key, phase=str(task.phase))
            if selector_cache_mismatch:
                task.attempt = 0
                task.dev_usage_relaunches = 0  # refunds never exceed attempt (#959)
                _rearm_generation(task)
            elif task.phase == Phase.ESCALATED:
                task.attempt = 0  # the human resumed deliberately; fresh budget
                task.dev_usage_relaunches = 0  # refunds never exceed attempt (#959)
                _rearm_generation(task)  # ...and into a fresh session-id namespace
            task.phase = Phase.PENDING  # deliberate reset, not a normal transition
        # Every path here dispatches a fresh triage leg (new, a restart after an
        # interruption or escalation): the work starts over, and `worked_s` keeps
        # every earlier attempt. `_accept_triage_plan`'s DONE closes it.
        self._work_clock_open(task, restart=True)

        feedback: Path | None = None
        while True:
            task.attempt += 1
            advance(task, Phase.TRIAGE_RUNNING)
            self._save()
            launch_floor_ns = time.time_ns()
            result = self._run_session(
                task,
                role="triage",
                prompt=self._triage_prompt(feedback, open_now),
                seq=task.attempt,
            )
            advance(task, Phase.TRIAGE_VERIFY)
            self._save()
            critical_reason = critical_session_reason("triage", result.result_json)
            if critical_reason is not None:
                self._escalate(task, critical_reason)
            diagnostic: dict[str, Any] | None = None
            if result.status != "completed":
                plan, errors = None, [session_failure_reason("triage", result)]
                diagnostic = self._session_failure_diagnostic(
                    task, launch_floor_ns, lambda doc: _triage_verdict(doc, open_now)
                )
            else:
                repairs = _normalize_bundle_names(result.result_json)
                plan, errors = validate_triage(result.result_json, open_now)
                for repair in repairs:
                    self.journal.append(
                        "sweep-bundle-name-normalized",
                        field=repair.field,
                        original=repair.original,
                        normalized=repair.normalized,
                    )
            self.journal.append(
                "triage-decision",
                attempt=task.attempt,
                session_status=result.status,
                ok=plan is not None,
                errors=errors,
                env_fault=result.env_fault,
                parked=result.parked,
                produced_work=result.produced_work,
                hook_channel_silent=result.hook_channel_silent,
                diagnostic=diagnostic,
            )
            if result.status != "completed" and result.env_fault:
                # transport/API failure (#194): pause rather than charge a triage
                # attempt for a session that never reached the API. The
                # ESCALATED-resume above resets task.attempt to 0 (fresh budget).
                self._escalate_session(
                    task,
                    env_fault_pause_reason("triage", result) + _diagnostic_suffix(diagnostic),
                    usage_limit_pause(result),
                )
            if result.status != "completed" and result.parked:
                # Parked on a human prompt (DW-348/DW-350): pause rather than charge
                # a triage attempt the adapter would not type into (fresh budget on
                # resume, as for env_fault).
                self._escalate_session(
                    task,
                    parked_pause_reason("triage", result) + _diagnostic_suffix(diagnostic),
                    usage_limit_pause(result),
                )
            if result.status != "completed" and not result.produced_work:
                # Never did anything (#727): the only route to a pause for a
                # prompt-blocked triage session, which never arms the stall gate
                # (see the migration twin). After env_fault and parked.
                self._escalate(
                    task,
                    no_work_pause_reason("triage", result) + _diagnostic_suffix(diagnostic),
                )
            if result.status != "completed" and result.hook_channel_silent:
                # No hook event of any kind reached this attempt (#752): pause
                # uncharged, like the migration twin, after the arms above.
                self._escalate(
                    task,
                    hook_channel_silent_pause_reason("triage", result)
                    + _diagnostic_suffix(diagnostic),
                )
            if plan is not None:
                return self._accept_triage_plan(task, plan, result.result_json, triage_path)
            if task.attempt >= self.policy.sweep.max_triage_attempts:
                self._escalate(task, _cap_reason("triage", result, errors, task, diagnostic))
            if result.status == "completed":
                # See the migration twin: no --feedback for unvalidated output (#752).
                feedback = self._write_feedback(
                    task,
                    "The triage result.json failed deterministic validation:\n- "
                    + "\n- ".join(errors),
                )

    def _accept_triage_plan(
        self, task: StoryTask, plan: TriagePlan, doc: dict[str, Any] | None, triage_path: Path
    ) -> TriagePlan:
        """Act on a validated triage plan: ``task`` to DONE, ``doc`` cached at
        ``triage_path``, the ``sweep-triage-result`` row and the ``post_triage``
        hook. Shared by a completed triage session and an adopted result (DW-642)."""
        advance(task, Phase.DONE)
        self._save()
        # Cache write failure must not discard this validated plan (DW-247).
        # Use a WRITE kind: `sweep-triage-reload-failed` means an existing
        # cache could not be read, not that a healthy triage could not save.
        # With no usable cache, resume re-triages this cycle;
        # `_publish_stranded_close` cannot recover its close at the no-open
        # exit, and `bmad-loop decisions` cannot reconstruct its decisions.
        # Written ATOMICALLY (DW-263): a short or refused write leaves either
        # no cache or a complete one, never torn JSON — and the older bytes
        # a transient read fault left behind were already unlinked in
        # `_ensure_triage`'s reload arm, so a refused write-back cannot leave a stale
        # plan for the next resume to replay, except where that unlink was
        # itself refused (`sweep-triage-cache-unlink-failed`) or the cache
        # faulted at the metadata probe, whose arm does not unlink: there the
        # older plan survives a refused write-back. A directory also reaches this
        # catch: `os.replace` onto it raises `IsADirectoryError` on POSIX or
        # `PermissionError` on Windows. Confined to the project root (#593,
        # DW-269): the plain writer resolved `.bmad-loop/`, `runs/` and the
        # run dir by name, so a link planted at any of them aimed the temp
        # and the published cache out of the project. The root is the
        # PROJECT that owns the run dir (`_decisions_phase` says why not
        # `self.workspace.root`), not `self.run_dir` — a file confined
        # against its own parent walks no components and refuses nothing.
        # A refused parent reaches this catch as `UnconfinedWriteError`,
        # itself an `OSError`, so it costs the cycle its cache and nothing
        # else. `OSError` alone: unlike `atomic_write_text`, the confined
        # helper never `resolve()`s, so DW-247's `RuntimeError` arm has
        # nothing to catch here.
        try:
            atomic_write_text_confined(
                triage_path,
                json.dumps(doc, indent=2),
                confine_root=_project_of_run_dir(self.run_dir),
            )
        except OSError as exc:
            self.journal.append("sweep-triage-cache-write-failed", errors=[f"unwritable: {exc}"])
        self.journal.append(
            "sweep-triage-result",
            bundles=len(plan.bundles),
            decisions=len(plan.decisions),
            already_resolved=len(plan.already_resolved),
            blocked=len(plan.blocked),
            skip=len(plan.skip),
        )
        self._emit("post_triage", task)
        return plan

    def _consume_triage_adoption(
        self, triage_key: str, triage_path: Path, open_now: set[str]
    ) -> TriagePlan | None:
        """Consume a ``resolve --adopt-result`` marker for ``triage_key`` (DW-642):
        the plan to act on instead of launching triage, or None to carry on as if
        no marker were there.

        The CLI confirmed a sha256-bound artifact with the operator and validated
        it structurally only; the open set exists only here (`_loop` applies the
        selectors and the migration), so this is the authoritative check. The
        marker is accepted only when it names this key and the escalated task's
        current attempt id, the attempt's ``result.json`` still hashes to the
        confirmed sha256, the document carries no CRITICAL escalation (the
        session path's gate), and `validate_triage` passes against ``open_now``.
        Accepting writes the cache and moves the task to DONE; the attempt's
        session record and ``triage-decision`` row stay non-completed — the human
        gesture substitutes the plan, it does not complete the session.

        A rejected marker on an ESCALATED task pauses at the escalation with an
        ``adopt rejected:`` reason (task stays ESCALATED, no session runs, the
        ledger is untouched); a plain resume then relaunches triage. A marker with
        no ESCALATED task to apply to is journaled and dropped. Either way the
        marker is removed: it is consumed once."""
        marker_path = adopt_marker_path(self.run_dir, triage_key)
        errors: list[str] = []
        marker: Any = None
        try:
            marker = _read_json(marker_path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            errors.append(f"adoption marker unreadable: {_bounded(str(exc))}")
        task = self.state.tasks.get(triage_key)
        if task is None or task.phase != Phase.ESCALATED:
            phase = "absent" if task is None else str(task.phase)
            errors.append(f"{triage_key} is not escalated (phase: {phase})")
            self._reject_triage_adoption(triage_key, None, marker_path, errors)
            return None
        task_id = triage_attempt_id(task)
        expected_sha: Any = None
        if not errors:
            if not isinstance(marker, dict):
                errors.append(f"adoption marker is not a JSON object: {type(marker).__name__}")
            else:
                if marker.get("story_key") != triage_key:
                    errors.append(
                        f"adoption marker names {_shown_value(marker.get('story_key'))}, "
                        f"not {triage_key}"
                    )
                if marker.get("task_id") != task_id:
                    errors.append(
                        f"adoption marker names attempt {_shown_value(marker.get('task_id'))}, "
                        f"not the escalated attempt {task_id}"
                    )
                expected_sha = marker.get("sha256")
                if not isinstance(expected_sha, str) or not expected_sha:
                    errors.append("adoption marker carries no sha256")
        artifact: TriageArtifact | None = None
        if not errors:
            try:
                artifact = read_triage_artifact(self.run_dir, task_id)
            except (OSError, ValueError, RecursionError) as exc:
                errors.append(f"result.json unreadable: {_bounded(f'{type(exc).__name__}: {exc}')}")
            else:
                if artifact is None:
                    errors.append(f"result.json of {task_id} is gone")
                elif artifact.sha256 != expected_sha:
                    errors.append(
                        f"result.json of {task_id} changed since the confirm "
                        f"(sha256 {artifact.sha256}, confirmed {expected_sha})"
                    )
        plan: TriagePlan | None = None
        repairs: tuple[_BundleNameRepair, ...] = ()
        if not errors and artifact is not None:
            # The session path's CRITICAL gate, which `validate_triage` does not
            # apply: a session that asked for a human before its channel went
            # silent is not overruled by adopting its plan.
            critical_reason = critical_session_reason("triage", artifact.doc)
            if critical_reason is not None:
                errors.append(f"result.json of {task_id} carries a {critical_reason}")
            else:
                repairs = _normalize_bundle_names(artifact.doc)
                plan, errors = validate_triage(artifact.doc, open_now)
        if plan is None or artifact is None:
            self._reject_triage_adoption(triage_key, task, marker_path, errors, task_id=task_id)
            raise AssertionError("adoption rejection returned")
        # Removed BEFORE the plan is acted on: a marker that outlived its
        # acceptance could be consumed a second time.
        try:
            marker_path.unlink(missing_ok=True)
        except OSError as exc:
            self._reject_triage_adoption(
                triage_key,
                task,
                marker_path,
                [
                    f"adoption marker could not be removed ({_bounded(str(exc))}); "
                    f"delete {marker_path} before resuming"
                ],
                task_id=task_id,
                unlink=False,
            )
        for repair in repairs:
            self.journal.append(
                "sweep-bundle-name-normalized",
                field=repair.field,
                original=repair.original,
                normalized=repair.normalized,
            )
        self.journal.append(
            "sweep-triage-adopted",
            story_key=triage_key,
            task_id=task_id,
            sha256=artifact.sha256,
            bundles=len(plan.bundles),
            decisions=len(plan.decisions),
            already_resolved=len(plan.already_resolved),
            blocked=len(plan.blocked),
            skip=len(plan.skip),
        )
        # Deliberate reset, not a normal transition: ESCALATED has no DONE edge,
        # and PENDING -> DONE is the legal path for a plan no session produced.
        task.phase = Phase.PENDING
        return self._accept_triage_plan(task, plan, artifact.doc, triage_path)

    def _reject_triage_adoption(
        self,
        triage_key: str,
        task: StoryTask | None,
        marker_path: Path,
        errors: list[str],
        *,
        task_id: str | None = None,
        unlink: bool = True,
    ) -> None:
        """Journal a refused adoption marker and remove it (DW-642). With an
        ESCALATED ``task`` the run pauses at the escalation with an ``adopt
        rejected:`` reason, mirroring `Engine._escalate`'s tail without its
        ``advance`` (ESCALATED -> ESCALATED is no transition); with no task it
        returns and triage carries on as if no marker were there."""
        if unlink:
            try:
                marker_path.unlink(missing_ok=True)
            except OSError as exc:
                errors = [
                    *errors,
                    f"adoption marker could not be removed ({_bounded(str(exc))}); "
                    f"delete {marker_path} before resuming",
                ]
        self.journal.append(
            "sweep-triage-adopt-rejected",
            story_key=triage_key,
            task_id=task_id,
            errors=errors,
        )
        if task is None:
            return
        reason = (
            f"{ADOPT_REJECTED_PREFIX}{_bounded('; '.join(errors) or 'invalid adoption')} "
            "(the confirmed triage result was not used and no ledger entry was closed; "
            f"`bmad-loop resume {self.state.run_id}` relaunches triage)"
        )
        self._save()
        gates.notify(
            self.policy,
            self.run_dir,
            pause_title(reason, triage_key),
            f"{display_critical_reason(reason, task.spec_file)} — then "
            f"`bmad-loop resume {self.state.run_id}`",
        )
        raise RunPaused(reason, PAUSE_ESCALATION, triage_key)

    def _extra_session_env(
        self, task: StoryTask, role: str, label: str | None = None
    ) -> dict[str, str]:
        # Triage and migration sessions read the ledger the orchestrator resolved,
        # not one they re-derive: `load_paths` layers the central TOML over the
        # legacy YAML, and a skill reading the YAML alone would triage a stale
        # ledger — or find none on a TOML-only install (#769). Bundle sessions
        # never read the ledger, so they stay byte-identical.
        if role != "triage" or label is not None:
            return {}
        return {"BMAD_LOOP_LEDGER": str(self.workspace.paths.deferred_work)}

    def _triage_prompt(self, feedback: Path | None, open_now: set[str] | None = None) -> str:
        prompt = "/bmad-loop-sweep"
        if open_now is not None and (self.only_ids is not None or self.min_severity is not None):
            ordered = (
                [dw_id for dw_id in self.only_ids if dw_id in open_now]
                if self.only_ids is not None
                else sorted(
                    open_now,
                    key=lambda value: (
                        len(value.removeprefix("DW-").lstrip("0") or "0"),
                        value.removeprefix("DW-").lstrip("0") or "0",
                        value,
                    ),
                )
            )
            prompt += " --only " + ",".join(ordered)
        if feedback is not None:
            prompt += f" --feedback {feedback}"
        return prompt

    # ------------------------------------------------------ ledger phases

    @staticmethod
    def _retro_item_spec(item: sprintstatus.ActionItem) -> deferredwork.EntrySpec:
        """The canonical DW entry one retro action item files as (DW-388).

        The ORIGIN is the identity: exactly ``retro action item <id>``, deduped
        against entries of any status (``dedupe_any_status``), so the item is
        filed once and a closed or archived twin keeps it from being filed again.
        Everything else is presentation: the action as the title (one-lined by
        the writer; the origin text when the action is blank or not a string), the
        retro document as ``source_spec`` when the item names one, and a reason
        naming the epic, owner and board status when the item carries them."""
        origin = f"retro action item {item.id}"
        title = item.action if item.action is not None and item.action.strip() else origin
        facts = []
        if item.epic is not None:
            facts.append(f"epic {item.epic}")
        if item.owner is not None:
            facts.append(f"owner {item.owner}")
        if item.status:
            facts.append(f"sprint-status status {item.status}")
        reason = "retrospective action item from sprint-status.yaml"
        if facts:
            reason += f" ({'; '.join(facts)})"
        return deferredwork.EntrySpec(
            title=title,
            origin=origin,
            source_spec=item.ref if item.ref is not None else "sprint-status.yaml",
            reason=reason,
            severity="low",
            dedupe_any_status=True,
        )

    def _ingest_retro_action_items(self, text: str) -> bool:
        """File every unseen, not-``done``, id-keyed retro action item from
        sprint-status's ``action_items:`` as a canonical DW entry, and publish the
        ledger when anything was minted (DW-388). Returns whether anything was.

        `_loop` calls it only on a FRESH sweep (cycle 1, no triage task yet) and
        never under the run's ledger doubt; `text` is the ledger `_loop` just read
        at the top of that cycle.

        The BOARD read degrades visibly: an unreadable board and a non-list
        ``action_items`` each journal `sweep-retro-ingest-unavailable` with a
        closed `ingest_cause` and the sweep carries on without ingesting. Absence —
        no board file, no ``action_items`` key — is silent: nothing to ingest is
        not a fault.

        `text` answers the "nothing new" case without touching state or the lock:
        the fold is the writer's own (`deferredwork.appended_text`), and with
        ``dedupe_any_status`` a twin seen in it cannot vanish before the locked
        pass (entries are never deleted, archive stubs keep ``origin:``). So a
        second sweep over the same board latches no debt, takes no lock, writes
        nothing and spawns no git.

        The WRITE is modelled on `_close_resolved`: the debt is latched ahead of
        the batched append (`_owe_ledger_commit`) and retracted on every outcome
        that definitively published nothing; a pre-write ledger fault (read,
        lock, `StateRootError`) journals the same row with
        `ingest_cause="ledger-unavailable"` and degrades — the items stay unfiled
        and the next fresh sweep tries again; `LedgerWriteError` and
        `LedgerLockReleaseError` propagate, because a repair write that failed or
        landed-then-faulted is not an ingest that found nothing. Unlike the close
        phase it arms no doubt on that degrade: every arm there is pre-write, so
        the bytes on disk are the ones `_loop` read and found fit, and nothing
        this method did makes them less so.

        The publish reads the run's doubt AT the call site, like the close
        phase's arms: `_loop` has already refused to call this under a doubt, but
        a doubt armed between the two — `_commit_ledger`'s own refusal arm on an
        earlier publisher — must still withhold rather than walk the file into
        HEAD.

        A v7 project has no sprint board, and its retro action items are prose in
        the epic retrospective, which nothing can read as records. The ingest is
        unavailable there: it journals `ingest_cause="no-board"` once per fresh
        sweep and reads no file."""
        if self._v7_sweep():
            self.journal.append("sweep-retro-ingest-unavailable", ingest_cause="no-board")
            return False
        try:
            items = sprintstatus.load_action_items(self.workspace.paths.sprint_status)
        except sprintstatus.ActionItemsMalformed as e:
            self.journal.append(
                "sweep-retro-ingest-unavailable",
                ingest_cause="action-items-malformed",
                error=str(e),
            )
            return False
        except sprintstatus.SprintStatusError as e:
            self.journal.append(
                "sweep-retro-ingest-unavailable",
                ingest_cause="sprint-status-unreadable",
                error=str(e),
            )
            return False
        if not items:
            return False
        # casefolded: a hand-typed `Done` is the same finished item, not a new one
        specs = [self._retro_item_spec(item) for item in items if item.status.casefold() != "done"]
        if not specs or deferredwork.appended_text(text, specs) == text:
            return False
        owed_here = self._owe_ledger_commit()
        try:
            minted = deferredwork.append_entries(self.workspace.paths.deferred_work, specs)
        except deferredwork.LedgerWriteError:
            # the atomic write failed and the original is untouched
            self._retract_ledger_commit(owed_here)
            raise
        except deferredwork.LedgerLockReleaseError:
            # the publish LANDED; the debt stays for the bytes on disk
            raise
        except (deferredwork.LedgerReadError, OSError, ValueError, StateRootError) as e:
            self._retract_ledger_commit(owed_here)  # every arm here is pre-write
            self.journal.append(
                "sweep-retro-ingest-unavailable",
                ingest_cause="ledger-unavailable",
                error=str(e),
            )
            return False
        new_ids = [dw_id for dw_id in minted if dw_id is not None]
        if not new_ids:
            # a rival filed every twin between `text` and the locked pass: zero
            # bytes written, nothing to settle
            self._retract_ledger_commit(owed_here)
            return False
        self.journal.append("sweep-retro-items-ingested", dw_ids=new_ids)
        # the ledger file: `append_entries` above wrote it. Gated on the run's
        # doubt at the call site (see `_close_resolved`'s guard inventory).
        if self._ledger_unfit_to_publish():
            self._withhold_ledger_publish("chore(sweep): ingest retro action items")
        else:
            self._commit_ledger(
                "chore(sweep): ingest retro action items",
                path=self.workspace.paths.deferred_work,
                family="ledger",
            )
        return True

    def _close_resolved(self, plan: TriagePlan) -> int:
        self._emit("pre_close_resolved")
        ledger = self.workspace.paths.deferred_work
        # DW-216: cycle-scoped, so a cycle whose close phase reads and writes fine
        # cannot inherit the previous cycle's fault. This method runs once per
        # cycle and FIRST, which is what makes the top of it the reset point — the
        # same discipline `_decisions_phase` gets from publishing with `=`.
        self._close_ledger_in_doubt = False
        # ONE locked read->edit->write for the whole batch (#286/#469). The
        # per-entry `mark_done` loop this replaces took the cross-process ledger
        # lock once per id, leaving a rival writer — a live run's harvest, the TUI
        # decision modal, `sweep --archive` — a window between every pair of
        # closures, so half this phase's closures could be lost while the other
        # half landed and the journal claimed all of them. `notes=` carries the
        # per-entry evidence the loop passed positionally, so the resulting ledger
        # text and the returned ids (order preserved, skips dropped) are unchanged.
        ids = [entry.id for entry in plan.already_resolved]
        # The write DEGRADES rather than propagating (DW-166). `mark_done_many`'s
        # locked `read_for_write` raises `LedgerReadError` on undecodable bytes,
        # and the lock itself can fail on `OSError` or `StateRootError`; bare, any
        # of them ended the whole sweep as crashed out of a bookkeeping phase that
        # runs before a single bundle. Entries staying `open` is the conservative
        # outcome — the next cycle re-triages them and closes them then — where a
        # crash loses the cycle. `ValueError` is the writers' `date` precondition,
        # unreachable from `_today()` and named for the same reason the DW-146
        # sibling handlers name it. `LedgerReadError` is a plain `Exception` and
        # `StateRootError` is not an `OSError`, so both must be spelled out.
        #
        # What does NOT degrade is the publish itself. `mark_done_many` ends in an
        # atomic write, and its `ENOSPC`/`EROFS`/failed-rename `OSError` reached
        # this tuple looking exactly like the lock's — the fault DW-166 never
        # named, swallowed along with the ones it did. `deferredwork._publish`
        # retypes it as `LedgerWriteError` (an `OSError` subclass, so the CLI and
        # TUI degrade arms are untouched) and this site re-raises it first: a
        # repair write that failed is not a phase that closed nothing, it is a
        # sweep that cannot keep its books, and the rule is AGENTS.md's —
        # observation may degrade, repair writes must raise.
        #
        # The commit below is gated on `closed`, THIS invocation's write — and a
        # process that dies between the publish and that commit replays with the
        # ids already `done`, so `closed` comes back empty and the guard skips the
        # commit of bytes the journal already claims. The debt is persisted ahead
        # of the write instead (`_owe_ledger_commit`), and `_loop` settles it at
        # the top of the resume. Only when there is something to write: an empty
        # plan spawns no git and owes nothing (DW-183/DW-185). And every outcome
        # below that definitively published nothing RETRACTS it, so a false debt
        # never outlives this phase to be settled against an operator's edit.
        owed_here = bool(ids) and self._owe_ledger_commit()
        try:
            closed = deferredwork.mark_done_many(
                ledger,
                ids,
                self._today(),
                "already resolved",
                notes=[f"already resolved: {entry.evidence}" for entry in plan.already_resolved],
            )
            # Computed INSIDE this `try` (DW-193) so the probe's read faults take
            # the degrade arm below rather than minting a second row of their own.
            # It runs only when this pass flipped nothing, so a fault here is a
            # pass that wrote no bytes and the degrade arm's retract is right.
            pending = not closed and self._resolved_write_pending(ledger, ids)
        except deferredwork.LedgerWriteError:
            # the atomic write failed and the original is untouched: nothing to
            # settle, so the debt is retracted on the way out
            self._retract_ledger_commit(owed_here)
            raise
        except deferredwork.LedgerLockReleaseError:
            # ...and its sibling: the publish LANDED and the lock's release then
            # faulted. Degrading that reads a close that happened as one that did
            # not, and skips the commit of bytes already on disk. The debt STAYS:
            # the bytes are on disk and uncommitted, which is what it is for.
            raise
        except (deferredwork.LedgerReadError, OSError, ValueError, StateRootError) as e:
            self._retract_ledger_commit(owed_here)  # every arm here is pre-write
            self.journal.append("sweep-resolved-close-unavailable", dw_ids=ids, error=str(e))
            # ...and the doubt is LATCHED (DW-216). This batch either could not read
            # the ledger or could not write it, so this cycle cannot claim the bytes
            # on disk are fit to publish — and the bundles `_cycle` dispatches after
            # the decision phase commit through `verify.commit_story` /
            # `verify.finalize_commit`, both of which open with a whole-tree
            # `git add -A`. Bare, a `mark_done_many` that half-wrote a decodable
            # ledger reached HEAD under a bundle's commit message, and an
            # undecodable one crashed `_write_intent`'s bare `read_for_write`, while
            # `_cycle`'s gate read a latch nothing here had armed. Its OWN latch and
            # not `_ledger_in_doubt`: `_decisions_phase` runs after this and
            # publishes its verdict with `=`, so writing the shared flag here would
            # be erased by a healthy decision phase — see the declaration in
            # `__init__`. `_prune_pre_answers` reads it too and refuses its
            # KEEP-list derivation, so a decodable half-write cannot prune a live
            # pre-answer either.
            self._close_ledger_in_doubt = True
            # ...and MIRRORED onto run state (DW-218/219), because the latch above
            # is instance-only: a crash between here and `_cycle`'s gate resumes
            # with it cleared. EVERY arming site persists, not just the decision
            # phase's tail publish — a close-phase-only fault leaves that phase's
            # local `ledger_in_doubt` False, so the publish would persist nothing.
            self._record_ledger_doubt()
            # `post_close_resolved` still fires and 0 is still returned: the phase
            # RAN, it just closed nothing, and a plugin watching the phase boundary
            # must not silently lose its pairing with `pre_close_resolved`.
            self._emit("post_close_resolved")
            return 0
        if closed:
            self.journal.append("sweep-resolved-closed", dw_ids=closed)
            # ...and the commit rides a guard on a LANDED WRITE — this pass's here,
            # or one already on disk on the `pending` arm below (DW-193). What it is
            # NOT is a guard on the ledger being dirty. The boundary that holds is
            # the PATHSPEC, so it is about dirt OUTSIDE the published file: an
            # operator's in-flight edits elsewhere in the enclosing repository stay
            # with their owner (DW-183/DW-185). Dirt INSIDE the ledger is a different
            # story and the pending arm widens it — `_commit_ledger` publishes the
            # whole file, so an out-of-band edit to the ledger (an operator's note, a
            # rival writer's half-landed change) rides into the `chore(sweep):`
            # commit beside the close it was asked to publish. The `closed` arm has
            # always had that property; what is new is that a pass which wrote
            # NOTHING can now trigger it. Accepted deliberately: the alternative is
            # a per-hunk publish this bookkeeping does not have, and the entry the
            # arm exists for — a durable close stranded off HEAD — is the worse loss.
            # The emptiness short-circuit inside `_resolved_write_pending` is what
            # keeps a phase that resolved nothing away from git ENTIRELY: with no
            # ids named there is no write to publish under either arm.
            #
            # The guard inventory across all ten `_commit_ledger` sites, since
            # it is not uniform and reading it as uniform is the trap:
            #   * SEVEN gate on a write result or a normally returned effect:
            #     both prunes (`dropped`, and `drop_pre_answer` answering True),
            #     `_ingest_retro_action_items` (DW-388: `append_entries` minting
            #     at least one id),
            #     this site's TWO arms (`closed`, and `pending` — the same landed
            #     write, read back off disk after a crash lost only its commit),
            #     `_decisions_phase` (`any_effect_landed`), and
            #     `_publish_stranded_close` — `_loop`'s empty-open-set recovery
            #     arm, which reads the SAME per-id reader as `pending`
            #     (`_done_on_disk`) over the CACHED triage plan and so gates on
            #     the same landed write. Two VIEWS of that one reader, combined
            #     with `or` (DW-222/DW-249): `all` over the plan's
            #     `already_resolved` ids, as `pending` does, and `any` over its
            #     `decisions` ids — the decision phase strands a close the same
            #     way this one does, since `record_decision` flips the entry to
            #     `done` on disk and `_decisions_phase` publishes only at its
            #     tail, one effect at a time. Two calls and not one merged `all`
            #     list: a union would AND the terms and narrow the arm. Its
            #     extra term is the CACHE: `triage{suffix}.json` for the
            #     current cycle must already be on disk, which is true only on a
            #     resume, so a fresh sweep over a ledger with nothing open still
            #     reaches no git at all.
            #   * THREE gate on something that does NOT prove a write: `_loop`'s
            #     post-recovery publisher counts recovered tasks (which may defer
            #     without editing the ledger), `_loop`'s cycle-boundary publisher
            #     gates on reaching the end of a cycle at all — since DW-223 it
            #     sits ABOVE the `no-progress` and `max-cycles` returns, so all
            #     THREE cycle exits share the one call and it no longer reads
            #     `progressed` (which a dropped answer could set without touching
            #     the ledger anyway) — and `_ensure_migration` gates on
            #     `if not errors:`, a verdict on the rewrite session rather than on
            #     bytes changing. The boundary publisher stays BELOW `_loop`'s
            #     ledger-fault / unfit-to-publish stops, which still return without
            #     publishing.
            # The RUN'S DOUBT (`_ledger_unfit_to_publish()`, the one reader of the
            # two cycle latches and the persisted DW-218/219 mirror) is a SECOND,
            # non-uniform gate laid over the ten, and which sites read it is the
            # other trap to read as uniform:
            #   * FIVE read it at the call site and journal
            #     `sweep-ledger-commit-withheld` instead of publishing:
            #     `_ingest_retro_action_items` (DW-388 — `_loop` also refuses to
            #     call it under the doubt, so the call-site gate covers only a
            #     doubt armed in between), this site's
            #     TWO arms and `_loop`'s post-recovery publisher, the debt settle
            #     included (DW-246 — all three
            #     run on a resume AHEAD of `_cycle`'s dispatch gate, so a run that
            #     KNEW its ledger was unfit published the whole file, half-write
            #     included, before the gate was ever consulted), and
            #     `_publish_stranded_close` (DW-250 — the gate sits above BOTH of
            #     its probes, and its row alone carries `dw_ids`, the union of the
            #     cached plan's already-resolved and decision ids it declined to
            #     prove; before DW-250 only its decision term read the verdict, so
            #     a doubted resume still published on an already-resolved id).
            #   * `_decisions_phase`'s tail publish already gated on the same
            #     reader, silently: its withhold is part of the walk's own verdict
            #     and is reported by `sweep-bundles-withheld` and the repeat stop,
            #     so it writes no row of its own.
            #   * `_loop`'s boundary publisher needs no gate of its own: it sits
            #     BELOW the unfit-to-publish stop, which returns first.
            #   * `_loop` reads it THREE times more, ahead of publishers rather
            #     than at them: the in-flight recovery pass is withheld whole (a
            #     re-armed bundle's own `commit_story` is a whole-tree `git add -A`;
            #     `sweep-bundles-withheld`), `_ensure_migration` is refused on the
            #     doubt's own `ledger-unreadable` stop before any rewrite session
            #     is spent — so its publisher never reads it itself — and the
            #     retro action-item ingest's call gate (DW-388) skips the ingest
            #     outright, silently, ahead of its own call-site read above.
            #   * Both store prunes are about a different file and never read it.
            # Reading is one direction; ARMING is the other, and since DW-244 it
            # IS uniform across the ledger family: every LEDGER-family site — the
            # migration publisher and `_publish_stranded_close` included, whether
            # or not it reads the doubt — arms the mirror on a refusal inside
            # `_commit_ledger`, while the store prunes neither read nor arm it.
            # A refusal at the boundary publisher, which sits BELOW the unfit
            # stop, is therefore honoured one cycle LATER: cycle N+1 withholds its
            # bundles and ends on the unfit stop, unless one of its own effects
            # lands and releases the arm.
            # A withheld publish is NOT a refusal: no target was probed and no git
            # was spawned, so it carries `reason="ledger-in-doubt"` (DW-217's token
            # for a ledger that READS but is unfit) rather than a fifth
            # `refuse_cause`.
            # Beneath all ten are TWO uniform floors, in this order:
            #   * the TARGET VALIDATION (DW-199/203/205), which asks whether the
            #     declared `family`'s file is still there and still readable before
            #     any git runs. It is what the per-site guards above cannot cover:
            #     each of them grades the phase's own WRITE, and the ledger can
            #     vanish or go undecodable AFTER that write — at which point
            #     `commit_paths` would have staged the absence as a DELETION.
            #     Every site declares its family; none derives one.
            #   * `_commit_ledger`'s `path_clean`, which makes any of them a no-op
            #     when the published file already matches HEAD.
            # The per-site guards are the early-outs that keep a phase which wrote
            # nothing from reaching git at all. What the write-result guards
            # cannot see is a publish a PREVIOUS invocation landed and never
            # committed — a replay closes nothing — so this site, the decision
            # phase and the retro-item ingest (DW-388) persist
            # the debt ahead of the write (`_owe_ledger_commit`) and `_loop`
            # settles it at the top of a resume.
            #
            # ...and BOTH arms sit behind the run's ledger-doubt verdict, the
            # inherited mirror in particular (DW-218/219): this phase runs at the
            # top of every cycle, ahead of the dispatch gate that reads the same
            # verdict, and its commit is of the FILE — so a resume that inherited
            # a doubt over a half-landed decision effect would walk that flip into
            # HEAD here, under this message, before `_cycle` withholds a single
            # bundle over the same bytes. A write that lands THIS pass is not a
            # release either: `_release_ledger_doubt` refuses an inherited arm on
            # exactly that proof. Withheld, the debt latched above stays for the
            # bytes on disk, the `sweep-resolved-closed` row still says what was
            # written, and the run ends where the doubt ends it. Same rule the
            # decision phase's tail publish and `_publish_stranded_close` apply.
            #
            # the ledger file: `mark_done_many` above wrote the ledger
            # ...withheld on the run's doubt (DW-246): on a resume this arm runs
            # ahead of `_cycle`'s dispatch gate, so it must read the same verdict
            # that gate reads. The close itself LANDED and its row above stands;
            # only the publish is withheld. It reaches HEAD through the human's
            # own commit (the notice's clean-worktree precondition) or through a
            # publisher in the fresh `bmad-loop sweep` that follows the repair —
            # never through this run: an inherited mirror is not released
            # in-process, and a repeating run with the doubt armed returns at the
            # unfit stop BEFORE the boundary publisher. Gate AT the call site, not inside
            # `_commit_ledger`: see the inventory above for the sites that stay
            # ungated on purpose.
            if self._ledger_unfit_to_publish():
                self._withhold_ledger_publish("chore(sweep): close resolved deferred-work entries")
            else:
                self._commit_ledger(
                    "chore(sweep): close resolved deferred-work entries",
                    path=self.workspace.paths.deferred_work,
                    family="ledger",
                )
        elif pending:
            # These ids read `done` on disk while this pass flipped none of them —
            # the shape a crash between a previous pass's write and its commit
            # leaves behind, and the one this arm exists for (DW-193). It is not the
            # only writer that can produce it; see `_resolved_write_pending` for what
            # the probe actually proves. No `sweep-resolved-closed` row: this pass flipped nothing
            # and must not claim otherwise — and `len(closed)` stays 0, so the
            # cycle's progress predicate is unchanged. Only the commit is missing,
            # and the diff being published IS the close of resolved entries, so the
            # message above describes it exactly; a distinct one would fork the two
            # publishers for no reader's benefit. `_commit_ledger`'s `path_clean`
            # makes this a no-op when the write already reached HEAD. The debt
            # this pass latched (`owed_here`) is NOT retracted here: the probe just
            # proved a durable close on disk, so a commit that degrades leaves a
            # real debt for the next resume's settle, exactly as the `closed` arm's
            # would.
            # ...and withheld on the run's doubt (DW-246), for the same reason as
            # the `closed` arm and with more at stake: this arm is REACHED ONLY on
            # a resume, which is exactly when the persisted mirror is the verdict
            # in force, and the stranded `done` it would publish sits in the same
            # file as whatever half-write armed that doubt. Kept as its own
            # `if`/`else` rather than folded with the arm above so each arm's gate
            # can be ablated on its own.
            if self._ledger_unfit_to_publish():
                self._withhold_ledger_publish("chore(sweep): close resolved deferred-work entries")
            else:
                self._commit_ledger(
                    "chore(sweep): close resolved deferred-work entries",
                    path=self.workspace.paths.deferred_work,
                    family="ledger",
                )
        else:
            # zero ids flipped is zero bytes written: nothing to settle
            self._retract_ledger_commit(owed_here)
        self._emit("post_close_resolved")
        return len(closed)

    def _done_on_disk(self, ledger: Path, ids: list[str]) -> frozenset[str] | None:
        """Which of `ids` read `done` in the ledger ON DISK, in ONE read (DW-193,
        split out under DW-249) — the shared reader behind `_resolved_write_pending`
        (the `all` view) and `_any_write_pending` (the `any` view). `None` means the
        ledger is ABSENT (`read_for_write`'s own answer); an empty `ids` answers an
        empty set WITHOUT reading, so a caller naming nothing takes no read at all.

        WHAT IT PROVES, exactly: that these ids read `done` NOW. Not that a previous
        pass of the caller's phase is what wrote them, and not that the bytes are
        still those of that write. This read takes NO cross-process ledger lock,
        where `mark_done_many` above took one for its read-edit-write, so the same
        rival writers that lock names — a live run's harvest, the TUI decision
        modal, `sweep --archive` — can have closed these entries instead, or can
        edit the file between this read and the publish. That is tolerable because
        of what the answer is USED for: a commit of the ledger file, which is the
        right outcome for a durable close whoever wrote it, and which
        `_commit_ledger` re-validates and no-ops on its own. It would NOT be
        tolerable for a claim about this run's work, which is exactly why
        `_close_resolved` writes no `sweep-resolved-closed` row on its `pending`
        arm and still returns `len(closed)`.

        POSITIVE PROOF, per id. `[]` back from a non-empty `ids` is ambiguous:
        `mark_done_many` skips both already-done ids AND ids the ledger holds no
        entry for. So an id counts here only when it parses to :attr:`DWEntry.done`
        — an id the ledger does not carry, or one carrying a status the format does
        not understand, is simply not in the answer, proves nothing and must not
        authorize a commit under either view. `.done`, never `not .open`, for the
        reason that property documents.

        `read_for_write`, not `read_for_observation`: this gates a PUBLISH, so its
        `None`/`LedgerReadError`/`OSError` answers belong in the caller's existing
        degrade arm rather than collapsing to an empty text that would read as "no
        entry is done" — the same answer a healthy ledger of open entries gives.
        Whether the file is actually dirty stays `_commit_ledger`'s `path_clean`
        question; this method spawns no git and asks no second one.
        """
        if not ids:
            return frozenset()
        text = deferredwork.read_for_write(ledger)
        if text is None:
            return None
        # LAST-wins on a duplicate id, where the writer's `_apply_done` locates the
        # FIRST. The two can disagree only on a ledger carrying duplicate ids, which
        # is a corrupt shape `duplicate_ids` refuses elsewhere; not handled here.
        entries = {entry.id: entry for entry in deferredwork.parse_ledger(text)}
        return frozenset(dw_id for dw_id in ids if dw_id in entries and entries[dw_id].done)

    def _resolved_write_pending(self, ledger: Path, ids: list[str]) -> bool:
        """Whether EVERY id in `ids` reads `done` in the ledger on disk (DW-193) —
        the state a crash between `mark_done_many`'s write and its commit leaves
        behind, which the resume's cached triage plan replays as an empty
        `mark_done_many` return. The `all` view over `_done_on_disk`, whose
        docstring holds everything about what one read does and does not prove;
        `_close_resolved`'s `pending` arm and `_publish_stranded_close`'s
        already-resolved term read through here.

        The empty-`ids` arm is CORRECTNESS, not merely an ordering nicety: `all()`
        over an empty sequence is vacuously True, so deleting it makes a phase that
        resolved nothing publish — the exact regression DW-185 closed. It also
        keeps that phase from taking this read at all, which is the property
        `test_a_phase_that_wrote_nothing_spawns_no_git` grades at the git seam. An
        absent ledger (`None` from the reader) proves nothing either.
        """
        if not ids:
            return False
        done = self._done_on_disk(ledger, ids)
        return done is not None and all(dw_id in done for dw_id in ids)

    def _any_write_pending(self, ledger: Path, ids: list[str]) -> bool:
        """Whether ANY id in `ids` reads `done` in the ledger on disk (DW-249) —
        the `any` view over the same one read, for `_publish_stranded_close`'s
        decision term. A decision-phase close is stranded per DECISION: each
        `_apply_decision_effect` flips its own entry, so one landed flip is a write
        the exit must publish whether or not the plan's other decision ids are
        still in the ledger, where the `all` view let one absent id veto its
        sibling's publish. Same DW-185 properties as the `all` view: `[]` answers
        False without reading, an absent ledger answers False, and an id the
        ledger does not carry or cannot parse contributes nothing — it vetoes
        ITSELF, no longer the others.
        """
        return bool(self._done_on_disk(ledger, ids))

    # `dict[str, Any]` per answer, not `dict[str, str]`: `unusable_answer_reason`
    # deliberately screens only the fields a reader consumes, so `resolution` and
    # `answered_at` can legitimately hold non-strings and a keep-open answer may
    # carry a corrupt `intent`. The narrower annotation read as a guarantee that
    # would justify deleting `_answer_str`; it never was one.
    #
    # THIRD return element (DW-200): the ids whose `build` answer was recorded while
    # `record_decision` reported writing no `decision:` line. RETURNED rather than
    # latched on `self`, so `_cycle` cannot hand `_materialize_bundles` a stale or
    # forgotten set — the same reason that argument is required there.
    def _decisions_phase(
        self, plan: TriagePlan
    ) -> tuple[dict[str, dict[str, Any]], int, frozenset[str]]:
        from . import decisions as decisions_store  # lazy: decisions imports sweep

        decisions_path = self.run_dir / "decisions.json"
        # The project that OWNS `run_dir`, not `self.workspace.root`: under a
        # `repo_root` override (in place, or a nested project under worktree
        # isolation, DW-379) the workspace root is the code repo while the run
        # dir — and the project-level pre-answer store — stay under the PROJECT,
        # so a workspace-rooted
        # confinement refused every write here and a workspace-rooted read
        # silently ignored the store. Derived from the run dir's own shape, which
        # no workspace swap moves.
        project_root = _project_of_run_dir(self.run_dir)
        # The orchestrator writes this store itself, but a crash mid-write, a hand
        # edit or an out-of-band writer can still leave it unreadable or wrongly
        # shaped — and every consumer below calls `.get(...)` on its values, so the
        # bare read let one malformed byte abort the whole sweep. Degrade exactly
        # the way `_ensure_triage`'s cache reload does (journal it, carry on with
        # what is usable): a decision left with no usable answer simply goes back
        # down the pending/skip path, which is where it was before anyone answered
        # it. Per-VALUE, not all-or-nothing, so one bad entry does not cost the
        # well-shaped rest their answers.
        #
        # `unusable` keeps the PER-VALUE drops so the two write-backs below
        # re-publish their parsed values unchanged: on that arm the degrade really is
        # in-memory and this method neither repairs nor trims the file. The
        # WHOLE-FILE arms cannot offer that — nothing per-value is left to carry —
        # and they split two ways by what the fault says about the bytes on disk:
        #
        # - A DECODE fault (`JSONDecodeError`, `UnicodeDecodeError`) or a non-object
        #   top level means the bytes themselves are corrupt, so `unusable` stays
        #   empty and the next write this phase makes for its own reasons (a
        #   seeded pre-answer, an in-run answer) replaces the corrupt file
        #   wholesale — that replacement IS the repair.
        # - An `OSError` at the metadata probe or the content read says nothing
        #   about the bytes: a store full of valid answers merely could not be read
        #   THIS cycle. Replacing it from an `answers` that started empty would
        #   turn a transient refusal into permanent loss of every answer it held
        #   (DW-264), so `store_unreadable` is set on those two arms alone and
        #   the SEEDED write-back below is withheld while it is set — the adopted
        #   answers stay in memory for this cycle's bundling and the row
        #   `sweep-decisions-store-write-withheld` names the ids that did not
        #   persist (a resume re-adopts them from the project store). The
        #   INTERACTIVE arm has no second copy, so there the PROMPT is withheld
        #   instead (`sweep-decisions-prompt-withheld`, below): an answer taken
        #   at a prompt this cycle would live in memory alone, and a crash before
        #   the bundle it authorizes is materialized would lose it — nothing reads
        #   a `build` back off the ledger's `decision:` line (#794 review). The
        #   withheld check precedes the write at the seeded site, so a withheld
        #   write is never also reported as a failed one.
        answers: dict[str, dict[str, Any]] = {}
        unusable: dict[str, Any] = {}
        malformed: list[str] = []
        store_unreadable = False
        store_fault = ""  # the refusal's text, for the prompt-withheld notice below
        # `stat()` + `S_ISREG`, not `is_file()` (DW-248, the DW-224 shape). The
        # convenience probe splits by RUNTIME on a metadata fault: 3.11-3.13
        # re-raise a `PermissionError` out of this bookkeeping read — aborting the
        # sweep before its saved answers can be consumed — while 3.14
        # swallows it and answers False. The explicit call makes the degrade the
        # comment above promises UNIFORM: absence and a non-directory path
        # component stay SILENT, as `is_file()`'s False was, and only a real
        # metadata fault earns the row — the same `sweep-decisions-reload-failed`
        # the content faults below write, since either way the store on disk
        # could not be used.
        try:
            store_mode = decisions_path.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            store_mode = None
        except OSError as exc:
            self.journal.append("sweep-decisions-reload-failed", errors=[f"unreadable: {exc}"])
            store_mode = None
            store_unreadable = True  # DW-264: the bytes may be fine; withhold the writes
            store_fault = str(exc)
        if store_mode is not None and stat.S_ISREG(store_mode):
            try:
                stored = _read_json(decisions_path)
            # Two arms, one row: the classes are disjoint (`JSONDecodeError` and
            # `UnicodeDecodeError` are both `ValueError`s), and the split exists
            # because only the I/O refusal earns the withhold flag — the decode
            # arm keeps wholesale replacement as its repair (comment block above).
            except OSError as exc:
                self.journal.append("sweep-decisions-reload-failed", errors=[f"unreadable: {exc}"])
                store_unreadable = True
                store_fault = str(exc)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self.journal.append("sweep-decisions-reload-failed", errors=[f"unreadable: {exc}"])
            else:
                if isinstance(stored, dict):
                    for stored_id, value in stored.items():
                        key = str(stored_id)
                        # `unusable_answer_reason`, not a local `isinstance`: the
                        # SAME schema `decisions.pending_missed_decisions` screens
                        # by (DW-142), so an id this loop refuses to answer is one
                        # that command re-offers instead of counting answered.
                        # The predicate is shared but store-PARAMETERIZED (DW-147):
                        # this is the run-local store, whose interactive writer
                        # legitimately records `effect: "close"`, so it alone
                        # passes `allow_close=True`. The pre-answer loop below
                        # reads a different file and passes False.
                        reason = unusable_answer_reason(value, allow_close=True)
                        if reason is None:
                            answers[key] = value
                        else:
                            unusable[key] = value
                            malformed.append(f"{key}: {reason} (<run>/decisions.json)")
                else:
                    self.journal.append(
                        "sweep-decisions-reload-failed",
                        errors=[f"not a JSON object: {type(stored).__name__}"],
                    )
        closed = 0
        # Adopt out-of-band pre-answers (a human answered decisions an earlier
        # unattended/abandoned sweep left). The ledger edits were already applied
        # when they answered, so here we only take the answer onboard — this run
        # won't re-prompt/re-skip and build answers materialize into bundles.
        # The store that answers THIS sweep's ledger: on v7 the pinned initiative's.
        pre = decisions_store.load_pre_answers(
            project_root, decisions_store.store_scope(self.paths)
        )
        # The ids adopted from the project store THIS cycle, not every id in
        # `answers`: the write-back rows below name exactly what this phase tried
        # to persist, not the answers the run store already held.
        seeded_ids: list[str] = []
        for decision in plan.decisions:
            if decision.id in answers or decision.id not in pre:
                continue
            pre_answer = pre[decision.id]
            pre_reason = unusable_answer_reason(pre_answer, allow_close=False)
            if pre_reason is not None:
                # `load_pre_answers` validates only the TOP level (decisions.py),
                # so a value here can be any JSON at all. Same degrade as the
                # run-local store above — same predicate, too, but configured for
                # THIS store: `allow_close=False`, because `apply_pre_answer`
                # applies a close to the ledger and never records one here, so a
                # `close` in this file is hand-seeded or corrupt and matches no
                # bundling lane (DW-147). Journaled in the same record, which is
                # why each entry names the store it came from: the two files are
                # different, only one of them is the one to hand-fix, and the
                # reason names the effect alone so the suffix is not duplicated.
                # Nothing is written back to the project store:
                # this phase never repairs either file, and re-answering the
                # decision out of band is what overwrites the unusable value.
                malformed.append(f"{decision.id}: {pre_reason} (project .bmad-loop/decisions.json)")
                continue
            answers[decision.id] = pre_answer
            self.journal.append(
                "decision-preanswered",
                dw_id=decision.id,
                effect=pre_answer.get("effect"),
            )
            seeded_ids.append(decision.id)
        if malformed:
            # The PER-VALUE record: one, however many values it covers, naming the
            # ids that lost their answer and the store each came from. It is not
            # the only one a read can write — a whole-file fault above journals its
            # own, so a run-local store that will not parse AND a malformed
            # pre-answer behind it produce two records, one per fault class. Ids,
            # store names and type names only: an answer's prose stays out of the
            # journal, the way `sweep-decision-option-mismatch` keeps it out.
            self.journal.append("sweep-decisions-reload-failed", errors=malformed)
        if seeded_ids and store_unreadable:
            # DW-264, withheld FIRST: while the store could not be read, no write
            # is attempted at all — so the failed row below is unreachable here and
            # a withheld write is never also reported as failed. Ids and the
            # store's basename only, never answer prose; both fields are already
            # routed (`dw_ids` keylist, `file` benign), so no new field is minted.
            self.journal.append(
                "sweep-decisions-store-write-withheld",
                file=decisions_path.name,
                dw_ids=list(seeded_ids),
            )
        elif seeded_ids:
            # Same helper as `decisions._write_store` (#363), but NOT for #363's
            # reason: `decisions_path` here is the PER-RUN file under
            # `.bmad-loop/runs/<id>/`, which init gitignores, so a stranded temp
            # was never untracked and never held `worktree_clean` False. The
            # project-level `.bmad-loop/decisions.json` is a different file with a
            # near-identical temp name — that is the exposed one. Taken anyway for
            # the fsync and the unique temp name, which two writers of one key
            # would otherwise collide on. Confined to the project root (#593):
            # replacing the NAME, as the bare replace did, left `.bmad-loop/` and
            # `runs/` above it resolved by name, and a link planted at either
            # aimed this write out of the project. The root has to be the PROJECT
            # (`project_root` above; its comment says why not
            # `self.workspace.root`) — and not `self.run_dir` either: a file
            # confined against its own parent walks no components at all, which
            # would refuse nothing.
            #
            # Guarded (DW-262), the DW-247 shape: a directory planted at the store
            # — which the `S_ISREG` probe above deliberately answers SILENTLY —
            # reaches `os.replace` here as `IsADirectoryError` (POSIX) or
            # `PermissionError` (win32), and a refused parent reaches it as
            # `UnconfinedWriteError`, itself an `OSError`. Bare, either aborted an
            # otherwise healthy sweep at a bookkeeping write of answers the human
            # ALREADY gave out of band. The answers stay in `answers` for this
            # cycle's bundling; the row says the store and the ids did not persist,
            # so a resume re-adopts them from the project store instead. Its own
            # kind, not `sweep-decisions-reload-failed`, which is a READER's row.
            # `OSError` alone: unlike `atomic_write_text`, the confined helper
            # never `resolve()`s, so DW-247's `RuntimeError` arm has nothing to
            # catch here.
            try:
                atomic_write_text_confined(
                    decisions_path,
                    # `unusable` first so a well-shaped answer always wins the key:
                    # the entries it holds are the ones the read above could not use,
                    # re-published unchanged rather than dropped by a write this
                    # method makes for an unrelated reason.
                    json.dumps({**unusable, **answers}, indent=2),
                    confine_root=project_root,
                )
            except OSError as exc:
                self.journal.append(
                    "sweep-decisions-store-write-failed",
                    file=decisions_path.name,
                    dw_ids=list(seeded_ids),
                    error=str(exc),
                )
        pending = [d for d in plan.decisions if d.id not in answers]
        answered_interactively = False
        # THREE flags, because the commit and the hand-back ask different
        # questions. `ledger_in_doubt` is the LAST attempt's verdict — set by the
        # degrade below, cleared by the next effect that succeeds — so it means
        # "the bytes now on disk are the ones an effect could not read".
        # `any_effect_faulted` is sticky and only shapes what the human is told. A
        # sticky flag on the commit would be wrong: a walk where DW-1 faults and
        # DW-2 then lands a human-authorized `decision:` line would leave that line
        # uncommitted immediately ahead of this cycle's bundles.
        # `any_effect_landed` is the NON-EMPTY PASS the commit needs beside the
        # withhold: `_apply_decision_effect` is this walk's only ledger write, so a
        # walk that ran none of them — every decision already answered, skipped
        # unattended, or dropped — published nothing and must spawn no git at all
        # (DW-183/DW-185). It is sticky in the other direction, and deliberately:
        # once an effect has written the ledger, a LATER fault is the withhold's
        # business, not this flag's.
        ledger_in_doubt = False
        any_effect_faulted = False
        any_effect_landed = False
        # whether THIS walk latched the commit debt (`_owe_ledger_commit`); a walk
        # that lands no effect retracts it at the end, and a `LedgerWriteError`
        # ahead of any landed effect retracts it on the way out. Declared ahead of
        # the DW-167 re-apply walk below because that walk is a ledger writer too,
        # and it latches the same debt for the same reason the interactive arm does.
        owed_here = False
        # DW-200's signal, collected in the interactive arm below and handed to
        # `_materialize_bundles` through `_cycle`: the ids whose `build` answer was
        # persisted while `record_decision` reported writing no `decision:` line.
        # It covers the False RETURN only.
        #
        # In-memory HALF of the verdict. The interactive arm persists the same id to
        # `state.sweep_unlanded_decisions` as it adds it here, and
        # `_materialize_bundles` checks the union, so an interruption between the
        # non-write and the drop resumes into the same refusal rather than into a
        # materialized bundle. This set is what carries the verdict for the run that
        # observed it; the state list is what carries it across a resume — and
        # `sweep_dropped_decisions`, a separate question again, is what stops the
        # ANNOUNCED drop from being repeated or revived.
        effect_unlanded: set[str] = set()
        # DW-167. The stored answer is written BEFORE the effect is applied (see the
        # interactive arm's comment below, which explains why that order stays), so
        # a crash in that window leaves `<run>/decisions.json` holding an
        # `effect: "close"` over an entry the ledger still lists as open. On resume
        # the read above accepts that answer — `allow_close=True` is correct for
        # this store (DW-147), its in-run writer is the legitimate producer — and
        # `pending` filters the id out, while no `_materialize_bundles` lane matches
        # `close`. The decision was therefore never re-asked and never applied.
        #
        # Closed on the READ side rather than by reordering the write: a stored
        # `close` for an id the LEDGER STILL LISTS AS OPEN is an effect that has not
        # landed, so re-apply it here instead of counting it consumed. "Still open
        # in the ledger" is the only discriminator — the mirror-image crash (effect
        # landed, answer write lost or not) leaves the entry `done`, which this walk
        # skips, so no second `decision:` line is ever added.
        #
        # Scoped to ids in THIS cycle's `plan.decisions` on purpose: `pending`'s
        # filter over that tuple IS the suppression DW-167 names, so an id the fresh
        # triage no longer asks about has no suppressed decision to repair and its
        # own routing already stands.
        reapply = [
            d
            for d in plan.decisions
            if isinstance(answers.get(d.id), dict) and answers[d.id].get("effect") == "close"
        ]
        if reapply:
            ledger = self.workspace.paths.deferred_work
            # REPAIR/WRITE (DW-146), the shape `_prune_pre_answers` reads in: this
            # open set GATES a ledger write, so absence and undecodable bytes are
            # both refused as unknown open work rather than collapsed to "nothing is
            # open". `is None`, never falsiness — an empty-but-PRESENT ledger
            # genuinely has zero open ids and correctly re-applies nothing.
            fault: str | None = None
            # DW-220 splits the two fault legs apart: `fault` still drives the
            # per-candidate rows for BOTH, while only a RAISED read arms the doubt
            # below — see the comment at the arm for why absence is excluded.
            ledger_read_faulted = False
            try:
                ledger_text = deferredwork.read_for_write(ledger)
            except (deferredwork.LedgerReadError, OSError) as e:
                ledger_text, fault = None, f"re-apply gate could not read the ledger: {e}"
                ledger_read_faulted = True
            else:
                if ledger_text is None:
                    fault = "re-apply gate could not read the ledger: the ledger file is gone"
            if fault is not None:
                # One row per CANDIDATE, not one per file: the news is per-decision
                # ("this answer may still be unapplied"), and a single file-shaped
                # row would name no id to chase. The kind is the one
                # `_HANDBACK_LEDGER_MISS` names, so an operator greps one spelling
                # for every non-write — but on the pure resume this walk exists for
                # nobody answered anything, `answered_interactively` is False and the
                # hand-back never prints, and unlike DW-200's lane below this arm
                # raises no notify. So the row is the journal record, not an
                # announcement. What DOES surface an unreadable ledger on that path
                # is `_prune_pre_answers` later in the same cycle:
                # `sweep-preanswer-prune-refused` with `reason="ledger-unreadable"`,
                # plus the `_prune_ledger_unreadable` carry that ends a repeating run
                # rather than committing bytes nobody could decode.
                for decision in reapply:
                    self.journal.append(
                        "sweep-decision-effect-unavailable",
                        dw_id=decision.id,
                        effect="close",
                        error=fault,
                    )
                # DW-220: the EXCEPT clause above arms the doubt, the absence leg
                # does not. This read attempted no effect, but it did OBSERVE the
                # ledger, and what it observed on that leg is bytes this process
                # could not decode or an OS that refused the read — the two classes
                # that make `_write_intent`'s bare `read_for_write` RAISE, which is
                # what a bundle dispatched later this cycle runs into. ABSENCE stays
                # out, on DW-176's discipline: `_loop`'s cycle-top read exits on
                # `no-open` before any dispatch, so a bundle can meet an absent
                # ledger at `_write_intent` only if the file vanishes MID-cycle —
                # a `MissingLedgerEntriesError` there since DW-252, not a thin
                # intent — and an absent ledger ends the NEXT cycle cleanly on
                # `no-open` rather than stopping this one.
                #
                # This sets the LOCAL `ledger_in_doubt`, which a later landed effect
                # clears, so the walk's own final verdict is unchanged by arming here
                # and neither is this phase's commit gate below. The RUN's mirror
                # (DW-218/219) is armed alongside it and TRACKS it within this
                # process — `_release_ledger_doubt` clears the mirror at the same two
                # sites that clear the local latch — but is not clearable ACROSS one:
                # a mirror inherited from `state.json` is a previous process's verdict
                # about bytes still on disk, and no effect landing here speaks to it.
                # That asymmetry is why the mirror is written at the ARM rather than
                # at the tail publish: a process that dies before the tail never
                # computes a final verdict at all.
                if ledger_read_faulted:
                    ledger_in_doubt = True
                    self._record_ledger_doubt()
                any_effect_faulted = True
                reapply = []
            else:
                still_open = deferredwork.open_ids(ledger_text or "")
                reapply = [d for d in reapply if d.id in still_open]
        for decision in reapply:
            answer = answers[decision.id]
            answer_key = _answer_str(answer, "key")
            # `key` and `label` come from the stored answer, which is the only place
            # they survive a resume; `resolution` and `intent` can come ONLY from an
            # agreeing option (DW-123's one agreement discipline — never
            # re-implemented here). The interactive arm above persists exactly
            # key/label/effect/answered_at, and the project store cannot hold a
            # `close` at all (DW-147), so no stored `close` answer ever carries a
            # `resolution` to prefer: reading one off the answer would be dead code
            # dressed as a fallback. `_apply_decision_effect` derives its note as
            # `option.resolution or option.intent`, so when NO option agrees — the
            # key is gone, or the label was re-authored — the walk degrades to a bare
            # `closed by human decision` with no detail, and the `decision:` line
            # carries the answer's label alone. That is the honest floor: the human's
            # rationale lived in the option they picked, and this cycle no longer has
            # it. The close still lands, which is the decision that was authorized.
            option = self._agreeing_option(decision, answer, answer_key)
            effect_option = DecisionOption(
                key=answer_key or (option.key if option else ""),
                label=_answer_str(answer, "label") or (option.label if option else ""),
                effect="close",
                intent=option.intent if option else "",
                resolution=option.resolution if option else "",
            )
            # Routed through `_apply_decision_effect` — the walk's ONLY ledger write
            # — so its landed boolean feeds the same three flags and the same commit
            # gate the interactive arm feeds, and the two dispositions below are the
            # interactive arm's, reused rather than re-decided.
            #
            # `require_open=True` is this walk's alone. The open-set gate above is a
            # FILTER taken outside `record_decision`'s lock, and a snapshot cannot
            # hold across the write it authorizes: a rival writer closing the entry
            # in that window left the ledger with a second `decision:` line over a
            # close already recorded, and this walk reporting it as a repair. The
            # predicate now runs inside the same locked read->edit->write as the
            # mutation, so the promise is enforced where it can actually be kept and
            # a refusal takes the `if not recorded:` arm below.
            # The debt is persisted ahead of the write (`_owe_ledger_commit`), as
            # the interactive arm does: the commit below is gated on
            # `any_effect_landed`, and a process that dies between this re-apply and
            # that commit replays with the entry already `done` — nothing to
            # re-apply, the `decision:` line dirty and unpublished. Idempotent.
            owed_here = self._owe_ledger_commit() or owed_here
            try:
                recorded = self._apply_decision_effect(decision, effect_option, require_open=True)
            except deferredwork.LedgerWriteError:
                # the atomic write failed and the original is untouched; only a
                # walk that has landed nothing retracts (an earlier effect's debt
                # is real). Both typed publish faults are `OSError` subclasses, so
                # they must be caught AHEAD of the degrade arm below.
                if not any_effect_landed:
                    self._retract_ledger_commit(owed_here)
                raise
            except deferredwork.LedgerLockReleaseError:
                raise  # the publish LANDED: the debt stays
            except (
                deferredwork.LedgerReadError,
                OSError,
                ValueError,
                StateRootError,
            ) as e:
                self.journal.append(
                    "sweep-decision-effect-unavailable",
                    dw_id=decision.id,
                    effect="close",
                    error=str(e),
                )
                ledger_in_doubt = True
                self._record_ledger_doubt()  # DW-218/219: at the ARM, not the tail
                any_effect_faulted = True
                continue
            if not recorded:
                # A race, not a contradiction: the entry was open when the gate
                # read and was retired or removed before this write. `ledger_in_doubt`
                # is left alone for the interactive arm's reason — a False return says
                # nothing about whether the bytes on disk are readable.
                #
                # THREE states here where the interactive arm has two, because this
                # walk passes `require_open=True`: the ledger file is gone, no entry
                # carries the id, or the entry is present and no longer open — a
                # rival writer closed it between the gate and the write, which means
                # the close this walk exists to repair is already recorded. Naming
                # the third as "no entry for this id" would send an operator hunting
                # a vanished entry that is sitting in the ledger, done. The probe is
                # a fresh best-effort read taken only to write the sentence: it is a
                # journal row, not a control decision, so a race between the refusal
                # and the probe can at worst mislabel a row nothing acts on.
                self.journal.append(
                    "sweep-decision-effect-unavailable",
                    dw_id=decision.id,
                    effect="close",
                    error=f"record_decision wrote no line: {self._non_write_state(decision.id)}",
                )
                any_effect_faulted = True
                continue
            self.journal.append(
                "sweep-decision-effect-reapplied", dw_id=decision.id, effect="close"
            )
            # NO `post_decision` emit, and that is not an omission. `pre_decision` and
            # `post_decision` BRACKET a human-decision item — the interactive arm emits
            # the first before `prompter.ask` blocks and the second once the effect
            # lands — so a plugin watching the pair sees one open and one close per
            # question actually put to a human. This walk puts no question to anyone:
            # it repairs an item whose `pre_decision` was emitted by the run that
            # crashed. Emitting only the close half here would hand that plugin an
            # unpaired `post_decision` for a prompt this process never opened.
            any_effect_landed = True
            ledger_in_doubt = False
            self._release_ledger_doubt()  # DW-218/219: mirror the clear, not just the arm
            closed += 1
        if not self.prompting:
            pending = [d for d in pending if d.id not in self.state.sweep_skipped_decisions]
            for decision in pending:
                self.journal.append("decision-skipped-unattended", dw_id=decision.id)
            if pending:
                gates.notify(
                    self.policy,
                    self.run_dir,
                    f"{len(pending)} deferred-work decisions pending",
                    "run `bmad-loop sweep` interactively to answer them",
                )
            # Quarantine LAST — after the journal rows AND the notify above, the
            # order `_quarantine`'s docstring promises. Persisting inside the loop
            # instead would leave a crash window between the last `_save()` and
            # the notify in which a resume finds every id already quarantined,
            # filters `pending` empty and never writes the ATTENTION line at all:
            # silently swallowing the announcement rather than repeating it.
            for decision in pending:
                self._quarantine(self.state.sweep_skipped_decisions, decision.id)
        elif store_unreadable and pending:
            # DW-264's interactive half, re-drawn (#794 review): while the run
            # store could not be read this cycle, an answer taken at the prompt
            # could not be persisted — the write is withheld for the reason above,
            # and unlike the seeded arm's adopted answers it has no second copy.
            # Taking it anyway left the authorization in memory alone: the effect
            # walk landed the ledger's `decision:` line, but nothing reads a `build`
            # back off that line, so a process that died between the answer and
            # `_materialize_bundles`' save resumed with the old store, re-asked the
            # question (or, unattended, quarantined it) and the human's `build` was
            # lost. So the question is NOT put: one row names the ids not asked,
            # the notice tells the human what to repair, and the decisions stay
            # pending and UNQUARANTINED — the unattended arm's quarantine is what
            # stops a repeated announcement, and these were never announced as
            # skipped — so the next interactive sweep over a readable store asks
            # them. `store_fault` is the refusal's own text; `dw_ids` and `file`
            # are the withheld row's fields, `error` is diagnostics-dropped.
            self.journal.append(
                "sweep-decisions-prompt-withheld",
                file=decisions_path.name,
                dw_ids=[d.id for d in pending],
                error=store_fault,
            )
            gates.notify(
                self.policy,
                self.run_dir,
                f"{len(pending)} deferred-work decisions not asked",
                f"{decisions_path} could not be read ({store_fault}), so an answer could "
                "not be persisted and none was taken — fix the file, then run "
                "`bmad-loop sweep` interactively again",
            )
        else:
            for decision in pending:
                # announce before blocking on input so observers (TUI, ATTENTION
                # watchers) can tell a sweep is waiting on a human
                self.journal.append(
                    "decision-pending", dw_id=decision.id, question=decision.question
                )
                gates.notify(
                    self.policy,
                    self.run_dir,
                    f"decision needed: {decision.id}",
                    decision.question,
                )
                self._emit("pre_decision", story_key=decision.id)
                option = self.prompter.ask(decision)
                # True from the moment the human answers, which is what the flag
                # means: `_return_after_decisions` owes them a hand-back whether or
                # not the effect below lands.
                answered_interactively = True
                answers[decision.id] = {
                    "key": option.key,
                    "label": option.label,
                    "effect": option.effect,
                    "answered_at": self._today(),
                }
                # Deliberately BARE, unlike the seeded write-back above (DW-262):
                # a human just answered at a prompt, and a write that FAILS must
                # stop the sweep loudly rather than be spent on a bundle a resume
                # cannot reconstruct — the seeded arm can re-adopt from the
                # project store; this one has no second copy. Not reached while
                # the store could not be READ this cycle (DW-264): that arm
                # withholds the prompt itself above, since a write here would
                # replace valid answers the refusal merely hid and an answer held
                # only in memory does not survive a crash.
                atomic_write_text_confined(  # same file, same reasoning as above (#363, #593)
                    decisions_path,
                    json.dumps({**unusable, **answers}, indent=2),  # as above
                    confine_root=project_root,
                )
                self.journal.append(
                    "decision-answered",
                    dw_id=decision.id,
                    key=option.key,
                    effect=option.effect,
                )
                # The effect DEGRADES per decision and the walk carries on
                # (DW-166), the same shape `cli.cmd_decisions` and
                # `tui.app._record_decision` took in the DW-146 pass — and the
                # handler sits here rather than inside `_apply_decision_effect`
                # so the row can name the decision it lost, exactly as those two
                # wrap `apply_pre_answer` at the loop.
                #
                # This is the reachable shape, not a theoretical one: `prompter.ask`
                # above blocks on the human, so a ledger that goes undecodable
                # while the prompt is open raises out of `record_decision`'s locked
                # `read_for_write`. And by then the answer is already persisted to
                # `<run>/decisions.json` and journalled as `decision-answered` — so
                # bare, the run recorded an answer whose ledger line never landed
                # and then crashed. (That ordering is deliberate and stays: the
                # human's answer must survive a crash. It is the reason this
                # degrade matters, not a thing to fix by reordering.)
                #
                # The publish is the exception to the degrade, as in
                # `_close_resolved`: a `LedgerWriteError` out of `record_decision`
                # means the human's answer is in `<run>/decisions.json` and the
                # ledger's atomic write FAILED — not a lock we never got, not bytes
                # we could not read — and that raises. The ordering above is what
                # makes the raise safe: the answer already survives the crash, and
                # a `build` bundle must not be dispatched off an authorization the
                # ledger could not record.
                #
                # And the debt is persisted ahead of it (`_owe_ledger_commit`):
                # the commit below is gated on `any_effect_landed`, this walk's
                # own write, and a process that dies between this effect and that
                # commit replays with the answer already saved — nothing pending,
                # no effect applied, the `decision:` line dirty and unpublished.
                # Idempotent, so one `_save()` per walk however many decisions.
                owed_here = self._owe_ledger_commit() or owed_here
                try:
                    recorded = self._apply_decision_effect(decision, option)
                except deferredwork.LedgerWriteError:
                    # the atomic write failed and the original is untouched. An
                    # EARLIER effect in this walk may have landed, and that debt
                    # is real; only a walk that landed nothing retracts.
                    if not any_effect_landed:
                        self._retract_ledger_commit(owed_here)
                    raise
                except deferredwork.LedgerLockReleaseError:
                    raise  # the publish LANDED: the debt stays
                except (
                    deferredwork.LedgerReadError,
                    OSError,
                    ValueError,
                    StateRootError,
                ) as e:
                    self.journal.append(
                        "sweep-decision-effect-unavailable",
                        dw_id=decision.id,
                        effect=option.effect,
                        error=str(e),
                    )
                    # What is skipped is everything that would claim the effect
                    # landed: no `post_decision` emit, and no `closed` increment,
                    # so the cycle's progress signal does not count a closure the
                    # ledger never received.
                    #
                    # What the human is left with differs by effect. The answer is
                    # already in `<run>/decisions.json`, so the next cycle reloads
                    # it into `answers` and `pending` filters the id out — nothing
                    # is RE-ASKED this run either way. For `close`, the entry stays
                    # open, and the DW-167 re-apply walk above is what picks it up:
                    # a later cycle (or a resume) finds the stored `close` over a
                    # still-open entry and applies it, so a ledger that reads again
                    # repairs itself without a new run. For `build`, the bundle
                    # still materializes from the stored answer. Dispatch requires
                    # the phase's final doubt to clear, for example when a later
                    # effect succeeds. The saved build is retained because a read
                    # fault does not prove that its entry is absent.
                    # DW-200's fourth drop lane is scoped to the
                    # False RETURN below, which is positive proof there is no entry
                    # to build for. Both outcomes are recoverable; crashing the
                    # sweep mid-walk is not, which is the trade this arm makes.
                    #
                    # `ledger_in_doubt` withholds this phase's commit below. The
                    # commit's pathspec IS the ledger, so a commit taken while the
                    # ledger on disk is the text an effect could not read publishes
                    # exactly those bytes — narrowing the scope bounds what else
                    # rides along, it does not make the ledger itself safe to
                    # publish, so the withhold is unchanged. It is the LAST
                    # attempt's verdict, not the walk's: a later effect that
                    # succeeds proves the ledger reads again and clears it, and
                    # that commit then carries the earlier decisions' lines too.
                    # `_close_resolved` refuses its commit on the same fault by
                    # returning early, but its question is simpler — one
                    # all-or-nothing `mark_done_many` batch, so nothing there can
                    # have landed, where this walk writes one decision at a time.
                    ledger_in_doubt = True
                    # DW-218/219, and THIS is the site the entry's stop repro runs
                    # through: the `continue` goes back into a loop whose next
                    # iteration blocks on `prompter.ask`, so a stop or crash at a
                    # LATER decision's prompt ends the process before the tail
                    # publish below ever runs. Mirrored here, at the arm.
                    self._record_ledger_doubt()
                    any_effect_faulted = True
                    continue
                # A False RETURN is the same silent non-write, so it takes the same
                # arm (DW-186). `record_decision` answers False in exactly two
                # states — no ledger file, and no entry carrying this id — and both
                # mean no `decision:` line landed, which is the very claim the
                # `except` above refuses to let the phase make. Bare, the discarded
                # boolean let `closed` count a closure and `post_decision` announce
                # one for an entry the ledger never received. The SAME journal kind
                # on purpose: `_HANDBACK_LEDGER_MISS` prints exactly one kind for an
                # operator to grep, and a second kind here would make that pointer
                # incomplete.
                #
                # `ledger_in_doubt` is deliberately left ALONE — neither set nor
                # cleared. The latch means "the bytes on disk are ones nobody could
                # read", and a False return says nothing either way about that:
                # `record_decision` answers False from its presence guard
                # (`_ledger_present`, DW-255) for a vanished ledger BEFORE it reads
                # anything — a REFUSED ledger raises there instead — so a vanished
                # ledger reaches here having read nothing at all, while a missing
                # entry reaches here off a perfectly good read. So the latch keeps
                # meaning what it meant —
                # the verdict of the last attempt that actually READ — and this arm
                # neither withholds a commit that may carry an earlier decision's
                # authorized line nor clears a doubt it cannot speak to.
                #
                # WHICH of the two states it was is named in `error`, because they
                # are not the same news: a missing entry is one retired id, where a
                # ledger that is gone means every earlier `decision:` line this walk
                # wrote went with it. The sentence comes from `_non_write_state` —
                # the same call the DW-167 re-apply walk makes — whose absence answer
                # is the observation reader's own `("", None)` (DW-265), not an
                # `is_file()` probe re-taken here (DW-281). The window is narrow but
                # real: a ledger refused at the recorder itself raises out of
                # `_ledger_present` and takes the `except` arm above, so this probe
                # sees a fault only when the ledger goes unreadable BETWEEN the
                # recorder's False answer and the probe. In that window `is_file()`
                # suppresses every OS error on Python 3.14 and answers False, so a
                # ledger sitting in place read as GONE, and on 3.11–3.13 it raised
                # the `PermissionError` straight out of this bare arm and ended
                # `run()`. Through the reader a refused ledger reads "holds no entry"
                # and the probe cannot raise. This is a journal sentence, not a
                # control decision: the helper's third sentence ("present but no
                # longer open") is reachable here only as a race — a rival writer
                # adding and closing the entry between `record_decision`'s refusal
                # and the probe — and a race between the two only ever mislabels a
                # row nothing acts on.
                if not recorded:
                    self.journal.append(
                        "sweep-decision-effect-unavailable",
                        dw_id=decision.id,
                        effect=option.effect,
                        error=f"record_decision wrote no line: {self._non_write_state(decision.id)}",
                    )
                    if option.effect == "build":
                        # DW-200. The build lane routed purely on the stored
                        # `effect`, so a `build` answer whose `decision:` line never
                        # landed still materialized a bundle and spent a dev session
                        # on an id the ledger holds no entry for. The close lane got
                        # this discipline from DW-186 — `closed` is not incremented
                        # and no `post_decision` is announced — and this set is what
                        # gives the build lane the same one, at the only place the
                        # non-write is known. Scoped to the False RETURN and to
                        # `build`: the `except` arm above is the unreadable-ledger
                        # case, whose accepted trade is unchanged, and a `keep-open`
                        # answer mints no bundle to withhold.
                        effect_unlanded.add(decision.id)
                        # ...and PERSISTED here, where the verdict is observed,
                        # rather than only returned. The answer is already on disk
                        # saying `build`, so between this line and the drop
                        # `_materialize_bundles` announces there is an interval in
                        # which a stop-and-resume would rebuild the engine, reload
                        # that answer, and — with the returned set rebuilt empty by
                        # the resumed phase — materialize the very bundle this
                        # verdict refuses. The non-write interval is never proof of
                        # success: a resume that finds the id here treats the line as
                        # unlanded, exactly as this frame did.
                        #
                        # A SECOND list beside `sweep_dropped_decisions`, answering a
                        # different question and replacing neither. This one means
                        # "this `build` answer's `decision:` line never landed";
                        # that one keeps its existing and only job, "this drop was
                        # already announced", which is what stops a resume from
                        # re-announcing or reviving the drop. A drop that ANNOUNCES
                        # this id clears it from here as it quarantines it there, so
                        # the two never both hold it and this list never becomes a
                        # second announcement gate. That is the only thing that
                        # clears it: an id a later cycle's triage stops raising keeps
                        # its entry for the life of the run, mints no bundle (the
                        # lane reading it is never reached for an id the plan does
                        # not raise) and is discarded with the run's state.
                        # No notify: the announcement is the drop's, and the
                        # announcement order (journal, notify, quarantine) is
                        # unchanged.
                        self._quarantine(self.state.sweep_unlanded_decisions, decision.id)
                    any_effect_faulted = True
                    continue
                # the ledger read and wrote, so the doubt the last fault raised is
                # settled — whatever it left on disk is now committable, and this
                # walk now HAS something to publish
                ledger_in_doubt = False
                self._release_ledger_doubt()  # DW-218/219: mirror the clear, not just the arm
                any_effect_landed = True
                self._emit("post_decision", story_key=decision.id, decision_action=option.effect)
                if option.effect == "close":
                    closed += 1
        # DW-216. The two arms above publish an OBSERVATION; a phase that attempted
        # nothing has none to publish, and that is the shape the unattended sweep
        # takes every time every decision is skipped. Bare, such a cycle handed
        # `_cycle`'s gate a False latch over a ledger that had gone bad mid-cycle
        # and the first bundle's `_write_intent` died on it. So when — and only
        # when — the phase both attempted no effect and observed no fault, take the
        # ONE read it does not otherwise take. It sits ABOVE the commit gate and
        # the hand-back so the verdict it computes is published before anything
        # acts on it, rather than after.
        #
        # The condition is what keeps this probe from masking the arms that already
        # spoke — every one of them, which is why `_close_ledger_in_doubt` is in it
        # beside the two phase locals: a close phase that faulted has ALREADY made
        # this cycle's observation, and a probe that re-read on top of it would arm
        # `_ledger_in_doubt` on the close phase's behalf, making that arm untestable
        # on any persistent fault class. Scoped, each arm owns a class no other
        # reaches.
        #
        # Arms on the two classes that make `_write_intent`'s bare `read_for_write`
        # RAISE and on nothing else: ABSENCE keeps DW-176's discipline — `_loop`'s
        # cycle-top read exits on `no-open` before any dispatch, so a bundle meets
        # an absent ledger at `_write_intent` only if the file vanishes mid-cycle
        # (a `MissingLedgerEntriesError` there since DW-252), and an absent ledger
        # ends the next cycle on `no-open`. Fixed `reason` token, fault text in
        # `error` — both already
        # `diagnostics._JOURNAL_DROP_FIELDS`, so neither needs new routing. The two
        # tokens land on ONE stop: `_loop`'s shared arm reports `ledger-unreadable`,
        # and a persistent `OSError` also trips `_prune_pre_answers`' own read,
        # which sets `_prune_ledger_inaccessible` — read FIRST by `_loop`, so that
        # precedence reports `ledger-inaccessible` and is unchanged by this probe.
        if (
            not ledger_in_doubt
            and not any_effect_landed
            and not any_effect_faulted
            and not self._close_ledger_in_doubt
        ):
            probe_ledger = self.workspace.paths.deferred_work
            try:
                deferredwork.read_for_write(probe_ledger)
            except (OSError, deferredwork.LedgerReadFault) as e:
                if isinstance(e, deferredwork.LedgerReadFault) and isinstance(e.__cause__, OSError):
                    e = e.__cause__  # Preserve the original OS attribution.
                self.journal.append(
                    "sweep-decision-ledger-refused",
                    ledger=str(probe_ledger),
                    reason="ledger-inaccessible",
                    error=f"{e.__class__.__name__}: {e}",
                )
                ledger_in_doubt = True
                self._record_ledger_doubt()  # DW-218/219: at the ARM, not the tail
            except deferredwork.LedgerReadError as e:
                self.journal.append(
                    "sweep-decision-ledger-refused",
                    ledger=str(probe_ledger),
                    reason="ledger-unreadable",
                    error=str(e),
                )
                ledger_in_doubt = True
                self._record_ledger_doubt()  # DW-218/219: at the ARM, not the tail
        if any_effect_landed and not ledger_in_doubt and not self._ledger_unfit_to_publish():
            # THREE conditions, and they are different questions. `ledger_in_doubt`
            # is the withhold: the last effect faulted, so whatever is on disk is
            # bytes nobody could read. `_ledger_unfit_to_publish()` is the CYCLE's
            # verdict rather than this walk's (DW-216): `_close_resolved` runs ahead
            # of this phase and can have half-written the ledger decodably, and this
            # commit's pathspec IS that file — a landed decision effect here proves
            # the ledger reads, it does not make the close phase's half-write
            # publishable. Without it the withhold, the dispatch gate and the repeat
            # stop all held while this one publisher walked the bogus flip into HEAD.
            # `self._ledger_in_doubt` inside the helper is still the PREVIOUS cycle's
            # value until the assign below, which is harmless because `_loop` never
            # starts another cycle after one that armed. `any_effect_landed` is the
            # non-empty pass:
            # `_apply_decision_effect` is this walk's only ledger write, so a walk
            # that answered nothing (every decision pre-answered, skipped
            # unattended, or dropped) wrote nothing, and no git is spawned
            # (DW-183/DW-185). This is one of the SEVEN sites gating on a write
            # result or returned effect; three gate on something weaker, and `path_clean`
            # is the uniform floor beneath all ten — the inventory is spelled out
            # at `_close_resolved`.
            #
            # The LEDGER FILE, not the project and not `self.workspace.root`: this
            # phase's write went to the ledger, and `implementation_artifacts` is
            # configurable to any absolute path (see `_commit_ledger`).
            self._commit_ledger(
                "chore(sweep): record deferred-work decisions",
                path=self.workspace.paths.deferred_work,
                family="ledger",
            )
        elif not any_effect_landed:
            # every effect faulted ahead of its write or wrote no line: nothing
            # this walk published, so nothing to settle. The withheld case —
            # an effect landed, then the LAST one faulted on undecodable bytes —
            # keeps the debt: those landed lines are on disk and uncommitted.
            self._retract_ledger_commit(owed_here)
        if answered_interactively:
            # ...on the CYCLE's verdict too (DW-216), for the same reason the commit
            # gate reads it: a hand-back that promised "sweep continues in the
            # background" while `_cycle` withheld every bundle over a close-phase
            # fault told the human the opposite of what the run was about to do.
            self._return_after_decisions(
                every_effect_landed=not any_effect_faulted,
                ledger_in_doubt=ledger_in_doubt or self._ledger_unfit_to_publish(),
            )
        # Assign the final verdict so a healthy phase clears any earlier doubt.
        self._ledger_in_doubt = ledger_in_doubt
        # ...and mirror it onto run state when it is a DOUBT (DW-218/219). In every
        # REACHABLE state this is a defensive no-op, never the first writer: each of
        # the five sites that sets `ledger_in_doubt = True` above records at its own
        # arm, and both sites that set it False go through `_release_ledger_doubt`,
        # so a True local here implies the mirror is already True. It cannot be the
        # persister precisely because the span between an arm and this line includes
        # a `prompter.ask` a stop or crash can end the process in — which is why the
        # arms own the write and this line only refuses to disagree with them.
        # Guarded on True on purpose: the
        # `=` above is a CYCLE-local clear, and letting it clear the persisted flag
        # too would hand the resume the same dispatch this entry exists to refuse.
        # This line is not a release path at all: `_release_ledger_doubt` is the
        # only one, it runs on the POSITIVE proof of a later effect landing, and it
        # clears the mirror only for an arm THIS process made while the close
        # phase's latch is clear — never off a `=` that merely recomputed a phase
        # verdict.
        if ledger_in_doubt:
            self._record_ledger_doubt()
        return answers, closed, frozenset(effect_unlanded)

    def _return_after_decisions(self, *, every_effect_landed: bool, ledger_in_doubt: bool) -> None:
        """Once the human has answered this cycle's decisions over an attached
        terminal, hand it back so the sweep runs its bundles in the background —
        detach a plain-shell client, switch a tmux client back to its origin. A
        plain foreground sweep (nobody attached, no return target) is untouched.

        We then go unattended for the rest of the run: a later --repeat cycle's
        input() would otherwise block forever in a window no one is viewing. New
        decisions defer via the unattended path instead, recorded for
        `bmad-loop decisions` or the next attended sweep.

        The trigger for that is "nobody can be relied on to answer here any
        more", NOT "the hand-back succeeded" — the two come apart on a failed
        return, in opposite directions. A *refused* switch is evidence the
        client is still in this window with a human in front of it (ATTENDED:
        keep prompting, which is the whole point of #227). Everything else
        reports only that no hand-back was verified — a detach that found
        nothing attached, an effect the backend cannot observe, no detach verb
        at all, or a switch the backend cannot vouch for (a timed-out verb, an
        unreadable client count, nothing attached to move) — and under that
        uncertainty going unattended is the outcome that does not strand a
        --repeat cycle on input(); the decisions it defers stay reachable via
        `bmad-loop decisions`. The `sweep-return-no-client` record keeps its
        name across that widening: it has always meant "no hand-back verified",
        which is what an unvouched switch reports too. Only a real return is
        announced: UNREACHABLE prints nothing, since there may be no one to
        read it.

        `every_effect_landed` says only what the printed line may CLAIM, never
        whether to hand back: the trigger above is unchanged, so a walk in which
        every effect faulted still detaches and still goes unattended. It is
        REQUIRED and keyword-only — there is exactly one caller, and a default
        would make the optimistic claim the thing a new caller inherits by
        forgetting. Sticky over the whole walk, unlike the flag that gates the
        phase's commit: a PARTIAL miss is still a miss to the human, and the line
        says "not every decision" rather than claiming a total one either way. The
        answers themselves are on disk in `<run>/decisions.json`, which the next
        cycle reloads, so what is short is the ledger alone. `bmad-loop decisions`
        reconstructs unanswered questions from triage files and the project-level
        pre-answer store; it does not read these run-local answers.
        `sweep-returned-after-decisions` and every other branch are byte-identical
        either way: the journal records the hand-back, and the
        misses are already attributed by `sweep-decision-effect-unavailable`."""
        from .tui import launch  # import-light: launch.py has no textual imports

        outcome = launch.return_attached_client()
        if outcome is launch.ReturnOutcome.ATTENDED:
            return
        self.prompting = False
        if outcome is launch.ReturnOutcome.RETURNED:
            self.journal.append("sweep-returned-after-decisions")
            # Report the final ledger verdict before the sticky partial-miss flag.
            if ledger_in_doubt:
                line = _HANDBACK_LEDGER_HALTED
            elif every_effect_landed:
                line = _HANDBACK_RECORDED
            else:
                line = _HANDBACK_LEDGER_MISS
            self.prompter.print_fn(line)
        else:
            self.journal.append("sweep-return-no-client")

    def _non_write_state(self, dw_id: str) -> str:
        """Which of `record_decision`'s non-write states an id is in, as the tail
        of a `sweep-decision-effect-unavailable` sentence.

        THREE states. Both arms of `_decisions_phase` call this (the interactive
        arm since DW-281), but only the DW-167 replay walk can be refused into the
        third by design: it passes `require_open=True`, so beside "no ledger file"
        and "no entry carries this id" it can also be refused for an entry that is
        present and no longer open — a rival writer closed it between the walk's
        gate and its write, which means the close being repaired is already
        recorded. That is not a missing entry and must not be reported as one:
        the operator would go hunting a vanished entry that is sitting in the
        ledger, done. The interactive arm passes no `require_open`, so it reaches
        the third sentence only as a race — an entry added and closed between
        `record_decision`'s refusal and this probe — which is prose on a row
        nothing acts on, not a state the refusal saw.

        A fresh best-effort read, taken only to write the sentence. The OBSERVATION
        arm (DW-146) is the right one precisely because nothing is written from it
        and it never raises — a ledger that has gone unreadable since the refusal
        answers the empty text, which falls through to "no entry carries this id",
        the same sentence the pre-DW-167 code gave. Absence is the reader's own
        `(None, None)` answer, not an `is_file()` pre-gate (DW-265): that gate
        suppresses every OS error on Python 3.14 and answers False, so a refused
        ledger was reported as GONE there — a sentence that tells the operator
        every `decision:` line already written went with it, when the file is
        sitting in place, unreadable. The reader is the presence-aware
        `observe_ledger`, not `read_for_observation`, for the mirror-image reason
        (PR #794 review): the text-only reader answers the same `""` for a
        present 0-byte ledger as for a missing one, so testing the text's
        truthiness called a ledger that EXISTS and holds no entry gone. `None`
        is absence; `""` is a present, empty ledger, and falls through to the
        missing-entry sentence like any other text without this id.

        `.done`, never `not .open` — the derivation `DWEntry.done`'s docstring
        exists to refuse. Two states of the entry fall through to the
        missing-entry sentence rather than claiming a close that did not happen.
        An entry whose status the format cannot read (`status: opne`, or no
        status line) is NEITHER open nor done: `require_open` refuses it, and
        reporting it as "no longer open" would tell an operator the entry was
        closed when what actually happened is that its status line is broken. An
        entry this probe finds OPEN was reopened or replaced between the refusal
        and the read, which is a race, not a state the refusal saw. Both take the
        sentence this row carried before the third state existed — the
        conservative direction. Nothing acts on the row either way; it is prose
        for an operator, not a control decision.

        FIRST match wins, agreeing with `_find_entry` — and so with the entry
        `record_decision` actually refused on — because a duplicated id would
        otherwise let this sentence describe a different entry than the write
        did."""
        ledger = self.workspace.paths.deferred_work
        text, fault = deferredwork.observe_ledger(ledger)
        if fault is None and text is None:
            return "the ledger file is gone"
        entry = next((e for e in deferredwork.parse_ledger(text or "") if e.id == dw_id), None)
        if entry is not None and entry.done:
            return "the ledger entry is present but no longer open"
        return "the ledger holds no entry for this id"

    def _apply_decision_effect(
        self, decision: Decision, option: DecisionOption, *, require_open: bool = False
    ) -> bool:
        """Record the human's decision on its ledger entry, answering whether a
        `decision:` line actually landed.

        The boolean is the CALLER's non-write signal, not decoration (DW-186).
        `record_decision` answers False in exactly the two states that mean no line
        was written — no ledger file at all, and no entry carrying this `dw_id` —
        and True only when it wrote one. Discarded, those two states are
        indistinguishable from a successful write at the call site, which then
        counts a closure and announces a `post_decision` for an entry the ledger
        never received.

        What False does NOT say is that the ledger was readable: the missing-file
        arm answers before any read. So the caller treats it as a non-write and
        nothing more — see `_decisions_phase`, which leaves `ledger_in_doubt`
        untouched on it for exactly that reason.

        `require_open` adds a THIRD non-write state, and only for the one caller
        that passes it: `_decisions_phase`'s DW-167 replay walk, whose whole
        premise is that the entry is still open (a done entry means the effect
        already landed, so re-applying would double-record it). Defaulted False,
        so the interactive arm — where a decision recorded on an entry someone
        else already closed is still what the human chose — is unchanged. The
        walk's own open-set gate is the FILTER; this is the ENFORCEMENT, taken
        inside `record_decision`'s lock because a snapshot read before the lock
        cannot hold across the write it authorizes.
        """
        ledger = self.workspace.paths.deferred_work
        detail = option.resolution or option.intent
        close_note = None
        if option.effect == "close":
            close_note = "closed by human decision" + (
                f": {option.resolution}" if option.resolution else ""
            )
        # ONE locked read->edit->write (#286/#469). As the `append_decision` +
        # `mark_done` pair it was two acquisitions with a window between them, and
        # a rival writer landing there saw an entry whose decision line says "close
        # it" and whose status still says open — a human answer half-recorded. The
        # bytes are identical to the pair's: `record_decision` inserts the decision
        # line before it applies the close, which is the order the pair produced.
        return deferredwork.record_decision(
            ledger,
            decision.id,
            self._today(),
            option.label,
            detail,
            close_note=close_note,
            require_open=require_open,
        )

    def _commit_ledger(
        self,
        message: str,
        *,
        path: Path,
        family: Literal["ledger", "store"],
        accepted_text: str | None = None,
        accepted_baseline_text: str | None = None,
        accepted_baseline_commit: str | None = None,
    ) -> _LedgerCommitOutcome:
        """Publish the orchestrator bookkeeping FILE a phase just wrote: that one
        file reaches HEAD, and everything else the enclosing repository is
        carrying is left dirty for whoever owns it. No-op when the file already
        matches HEAD.

        The rule is NAME THE FILE YOU PUBLISHED. `path` is the file the caller
        just wrote, and everything else follows from it: it is resolved, both git
        calls run in the resolved parent, and both are pathspec'd to the resolved
        basename. Nothing is derived from a role ("the project owns sweep
        bookkeeping") — the two families name different files because they write
        different files:

        * the eight ledger PUBLISHERS pass `self.workspace.paths.deferred_work`.
          The ledger hangs off `implementation_artifacts`, which
          `bmadconfig._resolve` accepts as any absolute path and
          `ProjectPaths.rebased` leaves unmoved when it sits outside the project
          — so it may be under the project, inside a disjoint `repo_root`, or in
          no repository at all, and git resolves the enclosing repository in all
          three. The WORKSPACE's copy, never `self.paths.deferred_work`, which is
          a different file in a different tree under worktree isolation.
        * the two pre-answer PRUNES pass `decisions.store_path(project, scope)`.
          The pre-answer store is a bare join off the project root
          (`decisions.STORE_REL`, per initiative on v7) that no config knob can
          move, and the run dir is the anchor no workspace swap relocates.

        `self.workspace.root` is refused at every site. Where `repo_root` names a
        tree DISJOINT from the project it is the separate CODE repo, so a
        workspace-rooted commit interrogated a tree the write never touched
        (DW-160 for the prunes, DW-175 for the publishers): the clean check
        passed, nothing was committed, and the worktree carrying the edit stayed
        dirty ahead of this cycle's bundles. A hardcoded project root fails the
        mirror-image way for the publishers, which is why they do not use one.

        RESOLVED, following symlinks — and that rationale belongs to the LEDGER
        publishers alone (DW-188). Their writer is `platform_util
        .atomic_write_text`, whose default `follow_symlinks=True` resolves the
        target, so a ledger symlinked into the project has its TARGET rewritten.
        Against the lexical parent the two disagreed: the clean check interrogated
        the link's own directory while the bytes landed in the target's
        repository, which then received no commit at all. Resolving here is what
        makes the check, the commit and that write name one file, so
        `follow_symlinks=False` semantics would be exactly wrong for them —
        agreement with the writer is the property, not link-hardening.

        The two PRUNES are a different case and the resolve is not doing that job
        for them. Their writer is `decisions._write_store` via
        `atomic_write_text_confined`, which takes the OPPOSITE symlink policy:
        `follow_symlinks=False` refuses to write through a link planted at the
        store's own name, and a lexical parent walk refuses a redirected directory
        above it. So a store reached through a link is a shape that writer REFUSES
        rather than one it follows, and the resolve here can only ever agree with
        the plain path it did write. It stays uniform because a per-family
        spelling would claim a distinction the callers cannot act on — not because
        the two writers agree about links. Nothing here should be read as a
        promise that a symlinked pre-answer store works; its own writer says it
        does not.

        Both git calls see ONE scope: `verify.path_clean` checks the resolved
        basename and `verify.commit_paths` commits that same single path. That is
        what bounds the blast radius to the published file (DW-183/DW-185) — an
        operator's unrelated in-flight edits in the enclosing repository stay
        dirty rather than riding into a `chore(sweep):` commit — and what
        quarantines a withheld ledger from a LATER commit in the same cycle
        (DW-187): a prune commits the pre-answer store alone, so the undecodable
        bytes the decision phase refused to publish are still unpublished.
        `worktree_clean`'s `:(exclude)policy.toml` wart is gone with it: a single
        pathspec naming one published file cannot reach `policy.toml`.

        `commit_paths` rather than a narrow twin of `commit_story`: it already
        commits an exact path list, and it is stronger than a hand-rolled pair —
        it forces `:(literal)` pathspecs (an `implementation_artifacts` carrying a
        `[`, `*` or `?` reaches here verbatim from the operator's config, where a
        bare operand is a wildmatch glob), keeps a missing-but-TRACKED path as a
        deletion to stage, wraps its own root resolve in `GitError`, and answers
        `None` for "these paths held no change". `_commit_ledger` already knows
        that from `path_clean`, so a `None` here has TWO causes and not one: the
        pathspec went clean between the two calls, or the single operand survived
        neither the working tree nor the index (`commit_paths`' `if not rels:`
        arm, which drops a path git has never seen so one optional operand cannot
        hard-fail a whole commit) — a ledger deleted and left untracked after the
        check reported it dirty. Both mean nothing was published, which is what
        the row below announces.

        `path_clean` still runs FIRST, and is load-bearing rather than an
        optimization: `commit_paths` opens with `git add`, so without the check an
        already-clean publish would stage and re-interrogate a file it had nothing
        to say about — reaching git, and the index, for a non-event. Idempotent
        replays make that the ordinary case, not the rare one: a resumed cycle
        re-closing ids already `done` reproduces the committed bytes exactly.

        A destination in NO repository degrades to a journal row naming the
        resolved directory and the error, and under this rule that degrade is
        REQUIRED rather than a kindness. `cli`'s sweep precondition only requires
        `paths.repo_root` to be a git repository, so neither the project nor a
        freestanding artifacts directory need be one, and `git status` there
        answers `fatal: not a git repository`. Letting that raise through would
        abort the whole sweep over a destination that will answer the same way on
        every cycle — strictly worse than the missed commit it replaces.
        `decisions.apply_pre_answer` degrades on `GitError` for the store ("best
        effort, so a non-git or dirty tree never blocks the on-disk record") and
        the STORE family keeps degrading on every `GitError`.

        The LEDGER family has one rule (DW-336): it degrades only on a typed
        not-a-repository answer (`verify.GitNotARepositoryError`, which
        `path_clean` raises off git's discovery-failure stderr) or a failed
        resolve; every other `GitError` propagates. `path_clean` used to raise
        one plain `GitError` for a missing repository, a timeout, a spawn failure
        and an index `git status` could not read, so a repair write followed by a
        timed-out `path_clean` carried on with a dirty ledger — the hazard the
        next paragraph names. The migration branch is outside the rule: its
        `unavailable` already ends the run through `_finish_migration_commit`.

        A `GitError` from a commit that was ATTEMPTED is the other half of that rule,
        and for the LEDGER family it propagates. `path_clean` runs first, so by the
        time `commit_paths` raises, git has already answered for this tree: the
        destination is a repository, the ledger is dirty in it, and the commit itself
        failed — a hook refused it, the index could not be written, the disk filled.
        That is not a destination that cannot be published to; it is a publication
        that failed, and the five ledger publishers raised on it before they were
        re-rooted (DW-175) — "their raise is the pre-existing contract, and nothing
        here should quiet a commit failure nobody asked to re-root", which the
        re-rooting then quieted by accident of sharing one handler with the store.
        Restored, because the degrade had a hazard behind it and not just a doctrine:
        the cycle's bundles run next, against a baseline this commit was meant to
        clean, and a dirty ledger there is swept into a story commit by
        `commit_story`'s `add -A` or discarded by a failed bundle's rollback —
        closures and `decision:` lines already journalled as landed. The STORE family
        keeps degrading on an attempted commit too, as it did before this PR (DW-160):
        its two prunes are the cycle's last call and a materialize-time drop, the
        on-disk record is what matters for a pre-answer, and re-dropping later is
        cheap. Observation may degrade, repair writes must raise (AGENTS.md); the
        ledger commit is the publication step of a repair, and the store commit is
        bookkeeping.

        The RESOLVE degrades to the same row for the not-a-repository reason, but
        from an arm of its OWN (DW-260): `path.resolve()` can raise `OSError` (a
        broken link chain, a permission-denied component) or `RuntimeError` (a
        symlink loop), and that pair is caught around the resolve alone, while
        the arm around `unpublishable_target`/`path_clean`/`commit_paths` catches
        `verify.GitError` alone. The split is by SITE, not by class, because the
        two faults say different things: a resolve that fails is the ledger's own
        path refusing to be walked — the readability fact `_cycle`'s dispatch
        gate withholds on — so the resolve arm ARMS the run's doubt for the
        ledger family exactly as the refusal arm below does, where a git fault
        after a successful resolve says nothing about readability and arms
        nothing. Narrowing the git arm loses no fault: `_run_git` translates
        spawn, timeout and decode faults into the `GitError` taxonomy,
        `verify.commit_paths` wraps its own resolves and `lstat` probes the same
        way, and `unpublishable_target` returns a token rather than raising.
        `verify.last_commit_for` guards its own resolve against the same pair.
        Inside that arm the ledger family degrades only on
        `GitNotARepositoryError` (DW-336, above); the store family on any
        `GitError`.
        Best effort applies to Git interrogation and resolution only: journal
        I/O failures propagate, as they do for other journal writes, and so does
        either arming arm's `state.json` write (`_record_ledger_doubt()` →
        `_save()`, DW-244/DW-260) — a repair write must raise, the doctrine every
        other arming site follows.

        `path` is a REQUIRED keyword argument with no default, replacing the old
        `root=None` arm and its runtime raise. That is strictly louder, not
        laxer: a caller that forgets to name the file it dirtied now fails at call
        time and under pyright, before any run, instead of on whichever branch
        first reached the raise.

        `family` is REQUIRED and keyword-only for exactly that reason, and it is
        DECLARED rather than derived (DW-199/203/205). Before it, this method
        published whatever `path` named without ever asking whether that file was
        still there or still readable, and `verify.commit_paths` deliberately keeps
        a missing-but-TRACKED path as a DELETION to stage — so a ledger removed
        after the phase wrote it was committed as a deletion under a
        `chore(sweep):` message, and a resume whose ledger held undecodable bytes
        published them and only then raised on them. `verify.unpublishable_target` is the
        guard, and it runs between the resolve and `path_clean`: after, because git
        is asked about the RESOLVED target (DW-188) and those are the bytes that
        would be published; before, because a refused publish must spawn no git at
        all — the same property the per-site guards buy. The two families need
        different validation (the eight ledger publishers read through
        `deferredwork.read_for_write`, the two prunes probe the type directly —
        though BOTH families require a REGULAR FILE and both name
        `target-not-a-file` when they do not get one, since DW-238), and
        the family is a caller's declaration because deriving it from the path
        would be precisely the "chosen by role" test the rule above refuses; a
        required keyword-only argument also makes a NEW call site fail under
        pyright rather than silently inherit a validation it does not want.

        A refusal journals `sweep-ledger-commit-refused` and returns, exactly as
        the other two no-op arms do — never a raise, because the read this guard
        takes is bookkeeping and not the sweep's own read. `refuse_cause` is one of
        FOUR fixed tokens (`target-absent`; `target-undecodable`, the ledger's own
        decode fault; `target-unreadable`, a probe that raised;
        `target-not-a-file` — EITHER family's target replaced by a directory (or,
        for the store, a link to one), whose literal pathspec `git add` would
        stage recursively; a FIFO or socket at the name takes the same token) and is minted for
        the reason `stop_cause` (DW-201), `drop_cause` and `regen_cause` were: the
        natural spelling is `reason`, which sits in
        `diagnostics._JOURNAL_DROP_FIELDS` and renders as a presence boolean, so a
        scrubbed dump could not tell the causes apart. The decode or OS fault
        rides in `error` beside it, which is dropped, and `file` carries the same
        lexical basename the sibling rows do. What this guard does NOT do is
        rescue the run: `_loop`'s own ledger read still refuses the same
        undecodable bytes right after the refusal and ends the run there (it raised
        until DW-197 degraded it; either way the cycle does not proceed), which is
        pre-existing behavior. What is gone is the publish that used to precede
        it. A LEDGER-family refusal also ARMS the run's doubt through
        `_record_ledger_doubt()` after its row (DW-244): the refusal says the
        ledger the run wrote cannot be published, which is the very fact
        `_cycle`'s dispatch gate withholds on — without the arm a refusal after a
        landed decision effect left the gate clear and the cycle's bundles reached
        `_write_intent`'s bare `read_for_write` on the same ledger. A store
        refusal says nothing about the ledger and arms nothing. The resolve arm
        above ARMS on the same terms and for the same fact (DW-260): a ledger
        whose `path.resolve()` raises is one whose component `read_for_write`'s
        `stat` walks too, so a bundle dispatched behind the degrade crashed in
        `_write_intent` exactly as it did behind a refusal. The git arm — a
        `GitError` after a successful resolve — does NOT arm: git declining to
        publish a file it could reach is bookkeeping, not evidence about the
        file. Both arming arms are ledger-family only. DW-336 leaves the
        ledger-family `target-unreadable` refusal a doubt-arming refusal, not a
        raise: DW-237 split the read `OSError` out of the undecodable cause, and
        DW-244's doubt arm withholds the cycle's bundles, so the carry-on hazard
        DW-336 closes for the git arm does not exist there.

        The guard NARROWS a window it does not close, and the residual is worth
        naming the way `_prune_dropped_pre_answer` names its own: a TRACKED target
        removed between `unpublishable_target`'s probe and `commit_paths`' `git add` is
        still staged as a deletion. Closing it would mean changing
        `verify.commit_paths`, whose missing-but-tracked deletion contract other
        callers rely on, so it stays out of bounds here — and the residual is a
        genuine race (a file removed inside a few milliseconds by something that is
        not this sweep), where the shapes this guard exists for are steady states
        the publisher walked into deliberately.

        Both no-op outcomes journal `sweep-ledger-commit-clean` (DW-191).
        `path_clean` also answers True for an ignored path, so a ledger under a
        gitignored `implementation_artifacts` was previously skipped with no row
        at all. The shared row states only that nothing was published; no extra
        git call distinguishes ignored, unchanged or disappeared operands.
        Appends stay outside the guarded Git operations so a journal write fault
        cannot be misreported as a publication failure.

        Under worktree isolation the commit call alone (`commit_paths`, or the
        migration's `commit_path_bound`) runs inside
        `Engine._main_checkout_commit_guard`, the cross-run integration lock
        (DW-658), so a publish never interleaves with another run's merge-back; a
        lock that cannot be taken, or a main checkout found off the run's target
        once it is held, pauses the run (`RunPaused` passes the `GitError` arm
        untouched) and a clean publish takes no lock. Because the wait can be long,
        `commit_paths`' target is validated AGAIN under the lock, so a ledger
        removed or replaced while the run waited takes the refusal arm (latch kept)
        rather than committing its deletion; the residual race above is then the
        milliseconds between that re-probe and `git add`. A dirty
        ledger-family publish (outside the migration branch) latches
        `sweep_ledger_commit_owed` (`_owe_ledger_commit`) before it enters the
        guard: the boundary and stranded-close publishers latch nothing of their
        own, so without it a lock pause would leave the ledger dirty with no
        resume settle; the success arm below clears the latch. The migration
        branch keeps its own idempotent committing tail, and a store-family prune
        is not latched (the on-disk record is what matters, re-dropping is cheap).

        `file` is the LEXICAL basename (`path.name`), never `target.name`, and
        that distinction is what makes it declarable (DW-192). The degrade row's
        other identifying field is `repo`, which — like `message` and `error`
        beside it — sits in `diagnostics._JOURNAL_DROP_FIELDS`, so a scrubbed dump
        retained nothing saying WHICH of the two published files went
        uncommitted. `file` is declared benign in
        `tests/test_portability_guard.py` and survives the scrub verbatim, and it
        can only be declared benign because every caller passes a code constant —
        `deferred-work.md` (`ProjectPaths.deferred_work`) or `decisions.json`
        (`decisions.STORE_REL`) — so the lexical tail is invariant by
        construction. The RESOLVED tail is not: the DW-188 resolve above follows
        a symlink to a target the OPERATOR named, so `target.name` can be
        arbitrary operator text of exactly the identifier shape `scrub_json`
        ships verbatim, and a benign row for it would be pre-approving that text.
        Bound beside `root` and before either `try` for the same reason `root` is,
        so the degrade row still names the file when the resolve is what failed.
        `repo` still carries the resolved directory for anyone reading the raw
        journal."""
        # `root` is re-bound off the resolved target below because the resolve
        # that derives it can itself fail; until it succeeds the only directory
        # known is the LEXICAL parent, which is what the resolve arm's degrade
        # row then names.
        root = path.parent
        # The LEXICAL tail, bound here rather than off `target` below: see the
        # docstring — it is a code constant at every caller, which is what lets it
        # be a benign (undropped) journal field, and the resolved tail is not.
        name = path.name
        # Bound ahead of both `try`s so neither is possibly-unbound below them: the
        # refusal short-circuits past the two git calls, and `sha`'s `None` is the
        # same "nothing was published" the clean arm reads.
        sha: str | None = None
        clean = False
        refusal: tuple[str, str | None] | None = None
        # TWO arms rather than one (DW-260), discriminated by SITE and not by class:
        # the resolve's fault says the ledger's own path cannot be walked, which is
        # the readability fact the dispatch gate withholds on; a git fault after a
        # successful resolve says nothing about readability. The one-tuple handler
        # that stood here could not tell them apart, so a refused resolve left the
        # run holding the ledger publishable. `ValueError` sits in the resolve arm's
        # tuple (DW-275): `Path.resolve()` raises it for an embedded NUL, and its
        # `UnicodeEncodeError` subclass for a lone surrogate, on CPython POSIX — the
        # same fold `engine._publication_refusal` makes.
        # Flipped the moment `commit_paths` is entered: a `GitError` after that
        # point comes from a commit git was asked to make, not from a tree it could
        # not read (see the docstring — `path_clean` has already answered).
        attempted = False
        try:
            target = path.resolve()
        except (OSError, RuntimeError, ValueError) as e:
            # `repo` (not `root`): an absolute host path, already routed out of
            # diagnostics dumps, exactly as `rearm-baseline-advance-failed` spells
            # the same value. The LEXICAL parent here — the resolve that would have
            # replaced it is what failed. `file` is what SURVIVES a dump: `repo`,
            # `message` and `error` are all dropped.
            self.journal.append(
                "sweep-ledger-commit-unavailable",
                message=message,
                repo=str(root),
                error=str(e),
                file=name,
            )
            # DW-260: the same arm the refusal branch below takes, for the same
            # fact — a ledger whose path cannot be resolved cannot be read by
            # `_write_intent`'s bare `read_for_write` either (its `stat` walks the
            # same component). LEDGER family only, AFTER the row, through the
            # mutate-then-`_save()` helper; see the refusal arm's comment for the
            # release contract and why neither cycle latch is touched.
            if family == "ledger":
                self._record_ledger_doubt()
            return "unavailable"
        try:
            root = target.parent
            # THE TARGET VALIDATION (DW-199/203/205), between the resolve and
            # `path_clean` for two reasons the docstring states: git is asked about
            # the RESOLVED target, and a refused publish must spawn no git at all.
            refusal = verify.unpublishable_target(target, family)
            if refusal is None:
                if accepted_text is None:
                    if accepted_baseline_text is not None:
                        raise RuntimeError(
                            "accepted migration baseline supplied without accepted rewrite"
                        )
                    # Preserve the generic clean short-circuit without catching
                    # journal write faults.
                    clean = verify.path_clean(root, target.name)
                    if not clean:
                        attempted = True
                        # DW-658: the integration lock (under isolation) around
                        # the commit alone — a clean publish above takes none.
                        # Latch the debt first, so a lock pause leaves a debt
                        # `_loop`'s top settle republishes on resume; the
                        # success arm below clears it.
                        if family == "ledger" and self._isolated:
                            self._owe_ledger_commit()
                        with self._main_checkout_commit_guard():
                            # The wait can be long: re-validate the target under
                            # the lock, so a ledger removed or replaced meanwhile
                            # takes the refusal arm below, not a commit of its
                            # deletion.
                            refusal = verify.unpublishable_target(target, family)
                            if refusal is None:
                                sha = verify.commit_paths(root, message, [target])
                else:
                    if accepted_baseline_text is None:
                        raise RuntimeError(
                            "accepted migration rewrite supplied without its baseline"
                        )
                    # Migration alone carries durable byte authority.  Keep the
                    # lexical path as the live identity so a redirected configured
                    # symlink cannot be hidden by the resolved Git operand. Not
                    # `attempted`: the re-raise arm below exists so a refused
                    # ledger commit cannot degrade into the next cycle's dirty
                    # baseline, and `_finish_migration_commit` already ends the
                    # run on `unavailable` — through this arm's journal row, which
                    # keeps the sanitized diagnosis a bare raise would drop.
                    # The baseline commit is the HEAD the accepted baseline was
                    # read beside: it is what lets the publisher tell a ledger
                    # that was never tracked from one a rival commit deleted
                    # after the baseline was taken.
                    with self._main_checkout_commit_guard():
                        sha = verify.commit_path_bound(
                            root,
                            message,
                            target,
                            accepted_text=accepted_text,
                            baseline_text=accepted_baseline_text,
                            baseline_commit=accepted_baseline_commit,
                            live_path=path,
                        )
        except verify.GitError as e:
            # DW-336: the LEDGER family degrades only on git's typed "no
            # repository here" answer or in the migration branch (whose
            # `unavailable` `_finish_migration_commit` turns into the run's end);
            # a timeout, a spawn failure, an unreadable index or an ATTEMPTED
            # commit is a publication that failed, and re-raises.
            if family == "ledger" and (
                attempted
                or (accepted_text is None and not isinstance(e, verify.GitNotARepositoryError))
            ):
                raise
            # `verify.GitError` ALONE: `_run_git` translates spawn/timeout/decode
            # faults and `commit_paths` its own resolves and `lstat` probes into
            # this taxonomy, and `unpublishable_target` returns rather than raises,
            # so nothing an `OSError`/`RuntimeError` arm could catch here escapes
            # the helpers untranslated. Reached by the ledger family only for a
            # destination in no repository (or the migration branch). The RESOLVED
            # directory in `repo`, which is the one git was actually asked about.
            # No doubt is armed: see the docstring.
            self.journal.append(
                "sweep-ledger-commit-unavailable",
                message=message,
                repo=str(root),
                error=str(e),
                file=name,
            )
            return "unavailable"
        if refusal is not None:
            cause, error = refusal
            # Outside the guarded git block, like every other row here, so a journal
            # write fault is never misreported as a publication failure. `error`
            # only where the refusal HAS a fault to attribute — an absent target has
            # no exception text, and an empty string would read as one.
            extra = {} if error is None else {"error": error}
            self.journal.append(
                "sweep-ledger-commit-refused",
                message=message,
                file=name,
                refuse_cause=cause,
                **extra,
            )
            # DW-244: the refusal is the run's evidence that the ledger it wrote
            # cannot be published, so it ARMS the doubt `_cycle`'s dispatch gate
            # reads. Bare, a ledger refusal after a landed decision effect
            # (`_decisions_phase`'s tail publish) left every latch clear — the
            # effect landed, so the walk's own verdict was False — and the cycle's
            # bundles went on to `_write_intent`, whose bare `read_for_write`
            # crashed on the same ledger the refusal had just declined. Every one
            # of the four `refuse_cause` tokens arms: each is the same fact for the
            # gate's purposes — including `target-absent`, on which that crash
            # is not the hazard (`_loop`'s cycle-top read exits on `no-open`
            # before any dispatch, so `_write_intent` meets an absent ledger only
            # if it vanishes mid-cycle, a `MissingLedgerEntriesError` since
            # DW-252): a bundle dispatched over an absent TRACKED
            # ledger commits with a whole-tree `git add -A`, which would stage the
            # ledger's DELETION under the bundle's message — the DW-199 hazard by
            # another route — so absence is withheld on too, at the cost that the
            # no-open notice then names a file to RESTORE rather than repair.
            # Where the refusal fires matters for WHEN it is honoured: at the
            # boundary publisher, which sits BELOW `_loop`'s unfit stop, the arm
            # lands after that stop already passed, so cycle N+1 withholds its
            # bundles and ends on the unfit stop — unless one of its own effects
            # lands and releases the arm. LEDGER family only — a store refusal is about
            # `decisions.json` and says nothing about the ledger. AFTER the row,
            # the announce-then-persist order `_quarantine` documents, and through
            # `_record_ledger_doubt()` (mutate-then-`_save()`, so it survives a
            # crash) rather than a bare assignment. Neither cycle latch is touched:
            # `_ledger_in_doubt` is `_decisions_phase`'s `=`-published verdict and
            # `_close_ledger_in_doubt` the close phase's, and the mirror is what the
            # one reader consults. A same-process arm, so it is released on the
            # resolved contract — a LATER landed effect while the close latch is
            # clear (`_release_ledger_doubt`) — which is intended: that is positive
            # proof the ledger reads and writes again, the same proof the walk's
            # own arms rest on.
            if family == "ledger":
                self._record_ledger_doubt()
            return "refused"
        # Git has now answered for the LEDGER: it is at HEAD, either because this
        # commit put it there or because it already was. That settles any debt a
        # publisher latched (`_owe_ledger_commit`) — and only that answer does:
        # the degrade and refusal arms above return with the latch untouched,
        # since a destination in no repository, or a target that is absent or
        # undecodable, says nothing about whether the write reached HEAD, and
        # neither does the `commit_paths` race below (dirty, then gone untracked
        # before `git add`), which is why `clean or sha` and not `not refusal`.
        # A debt that survives to run end costs the next resume one `path_clean`.
        # The STORE family never latches and never clears.
        if (
            family == "ledger"
            and (clean or sha is not None)
            and self.state.sweep_ledger_commit_owed
        ):
            self.state.sweep_ledger_commit_owed = False
            self._save()
        if sha is None:
            # Already clean/ignored, or raced clean between the two calls. Absence
            # reaches here only as that RACE — a target removed after the guard
            # above read it and left untracked, which is `commit_paths`' `if not
            # rels:` arm. A plainly-absent target never gets this far; it took the
            # refusal arm before `path_clean` ran.
            self.journal.append("sweep-ledger-commit-clean", message=message, file=name)
            return "clean"
        self.journal.append("sweep-ledger-commit", message=message, commit=sha, file=name)
        return "committed"

    def _withhold_ledger_publish(self, message: str, *, dw_ids: list[str] | None = None) -> None:
        """Journal a ledger publish the RUN declined to attempt because it already
        holds the ledger unfit to publish (DW-246) — `sweep-ledger-commit-withheld`
        with the `message` the publish would have carried, the LEXICAL basename in
        `file` (`deferred-work.md`, as every sibling `_commit_ledger` row spells
        it — DW-192) and `reason="ledger-in-doubt"`. `dw_ids` (DW-250) is the
        list of ids the declining publisher would otherwise have set out to prove,
        emitted ONLY when given: `_publish_stranded_close` names its cached plan's
        already-resolved and decision ids, `_publish_bundle_close` (DW-556) the
        landed bundle's `bundle_closes_intended`, `_publish_deferred_ledger`
        (DW-567) the deferred bundle's `dw_ids`, while the three DW-246 callers
        deliberately pass none — `_close_resolved`'s arms have `closed` and `ids`
        in scope, but their DW-246 row shape stays unchanged. `diagnostics`
        already routes the field by name (`_JOURNAL_KEYLIST_FIELDS`).

        A row of its OWN rather than a fifth `refuse_cause` on
        `sweep-ledger-commit-refused`: a refusal is `verify.unpublishable_target`'s
        verdict about the target's BYTES, and here no target was probed and no git
        was spawned — the verdict is the run's, formed earlier by whichever arm
        raised the doubt, and `_ledger_unfit_to_publish()` is the only thing this
        row reports on. Widening `refuse_cause` would also widen a `Literal` that
        `Engine._carry_harvested_deferrals` dispatches on exhaustively.
        `ledger-in-doubt` rather than the dispatch gate's `ledger-unreadable`:
        that gate chose the repeat stop's token because it ends on that stop; a
        withheld publish happens over a ledger that READS, which is exactly the
        state DW-217 minted `ledger-in-doubt` for at the pre-answer prune.

        This helper writes the row and nothing else. It never wraps the
        `_commit_ledger` call it stands in for: each gate sits AT its call site so
        `test_every_sweep_ledger_commit_names_its_own_tree` still counts every
        publisher, and so the publishers that deliberately stay ungated (see
        `_close_resolved`'s inventory) can."""
        fields: dict[str, Any] = {
            "message": message,
            "file": self.workspace.paths.deferred_work.name,
            "reason": "ledger-in-doubt",
        }
        if dw_ids is not None:
            fields["dw_ids"] = dw_ids
        self.journal.append("sweep-ledger-commit-withheld", **fields)

    # ---------------------------------------------------------- bundles

    def _agreeing_option(
        self, decision: Decision, answer: dict[str, Any], answer_key: str
    ) -> DecisionOption | None:
        """The stored answer's key resolved against THIS cycle's decision, but only
        when the option it lands on is still the one the human answered.

        `Decision.option` matches on KEY ALONE, and a key is a position in a list a
        later triage re-authors freely: `_ensure_triage` mints a fresh
        `triage-<n>.json` per repeat cycle while `answers` persists for the whole run
        in `<run>/decisions.json`, and a pre-answer is resolved against a triage
        minted after it was recorded. Either provenance can hand a caller ONE
        question's answer beside a DIFFERENT question's option (DW-118: a stored
        `build` answer keyed "1" met a fresh option "1" spelled "Close as decayed",
        and the bundle shipped the stale intent under the close label). `label` +
        `effect` is the whole agreement test — the only two fields BOTH provenances
        always carry (`record_pre_answer` stores the chosen option's full semantics;
        an in-run answer is written with key/label/effect/answered_at) — and a
        disagreeing option is discarded outright, its mismatch journaled the way
        `sweep-bundle-name-discarded` is.

        ONE agreement discipline for every site that resolves a stored answer against
        a live option (DW-123): the build lane had this test inline while the
        keep-open lane trusted the stored `effect` with no resolution at all, so a
        renumbered option let a stale keep-open answer suppress a bundle under a
        `human-chose-keep-open` skip that reads as the human's decision. Both lanes of
        `_materialize_bundles` run it, and since DW-167 so does `_decisions_phase`'s
        re-apply walk — a THIRD caller, and the only one outside this file's bundling
        half. What the callers differ on is the DISPOSITION of a `None`: the build
        lane falls back to the answer's own intent, the keep-open lane drops the
        answer, and the re-apply walk lands the close anyway with an empty note. See
        each call site.
        """
        option = decision.option(answer_key)
        if option is None:
            return None  # nothing resolved, so there is nothing to describe
        label_matched = option.label == _answer_str(answer, "label")
        if label_matched and option.effect == _answer_str(answer, "effect"):
            return option
        # No triage prose in the record (labels, questions): the fields are closed
        # effect enums and a bare boolean. `answer_effect` says which CALLER wrote the
        # record — it is the stored answer's own effect, invariant per caller but no
        # longer invariant across the three that reach here, and it is what separates
        # a discarded build option from a discarded keep-open one, and both from a
        # re-apply walk's `close` (DW-167), in a journal all three write with the same
        # kind.
        self.journal.append(
            "sweep-decision-option-mismatch",
            decision=decision.id,
            key=answer_key,
            option_effect=option.effect,
            label_matched=label_matched,
            answer_effect=_answer_str(answer, "effect"),
        )
        return None

    def _live_open_ids(self) -> set[str] | None:
        """The ledger's CURRENT open ids, or `None` when the read refused (DW-214).

        One place owns the read-and-degrade, so the screen in
        `_materialize_bundles` below reads as a screen rather than as I/O
        handling.

        REPAIR/WRITE (DW-146), never `read_for_observation`, and this is the
        decision that can be got backwards: the set does not DESCRIBE the ledger
        for a reader, it AUTHORIZES spending a dev session on a stored `build`
        answer. The observation arm answers `("", fault)` on both of its fault
        classes, and `open_ids("")` is empty — which under that screen reads as
        "no id is open" and would drop every adopted build answer in the cycle at
        once. The repair arm keeps absence (`None`) and undecodable bytes
        (`LedgerReadError`) distinguishable from a genuinely empty ledger, which
        is what lets the degrade keep every answer instead.

        `None` on all three fault classes, each under its own FIXED `reason`
        token — the triad `_prune_pre_answers` established: `ledger-absent` (not
        there), `ledger-unreadable` (there, undecodable), `ledger-inaccessible`
        (there, the OS refused). The raw journal distinguishes the repairs;
        `bmad-loop diagnose` reduces both `reason` and `error` to presence flags,
        so these tokens do not survive that export. Absence carries no `error`:
        there is no fault text, only the fact.

        A FOURTH refusal, `ledger-in-doubt`, mirrors the one DW-217 gave
        `_prune_pre_answers` and is the only one of the four taken with the ledger
        PERFECTLY READABLE. It covers the decodable fault class the three reads
        cannot see — a `record_decision` or `mark_done_many` that flipped a
        `status:` and then failed before writing its line — where the bytes read
        back fine and an id the aborted write retired reads as not-open. Here that
        would discard a human's recorded `build` answer, notify, and quarantine the
        id in PERSISTED run state for the rest of the run, so a resume taken after
        the operator repairs the ledger still skips it: strictly worse than the
        prune's consequence, off the same unfit bytes. Like its sibling it sits
        BELOW the read arms — they own the classes they observe, each with its own
        token — and it carries nothing, because the latch it reads is already
        `_loop`-bound.

        None of the four sets a repeat-boundary carry of its own, unlike
        `_prune_pre_answers`' two raising arms. If the cycle reaches that method,
        its fresh read owns the carry. This helper only guarantees degradation
        during materialization: a later `_write_intent` read can still raise
        before pruning runs.

        Arms NO ledger doubt, unlike the DW-167 re-apply gate whose read shape
        this otherwise copies verbatim. Doubt withholds every bundle in the
        cycle, far beyond the one screen this refusal is entitled to degrade —
        and the degrade here is already the conservative direction: a refused
        read screens NOTHING, so every answer keeps the disposition it had.
        Writes nothing — not the ledger, not `<run>/decisions.json`, not the
        project store — and spawns no git.
        """
        ledger = self.workspace.paths.deferred_work
        try:
            text = deferredwork.read_for_write(ledger)
        except (OSError, deferredwork.LedgerReadFault) as e:
            if isinstance(e, deferredwork.LedgerReadFault) and isinstance(e.__cause__, OSError):
                e = e.__cause__  # Preserve the original OS attribution.
            # The class name rides beside the message because "[Errno 13]
            # Permission denied" alone does not say which refusal it was.
            self.journal.append(
                "sweep-decision-open-set-refused",
                ledger=str(ledger),
                reason="ledger-inaccessible",
                error=f"{e.__class__.__name__}: {e}",
            )
            return None
        except deferredwork.LedgerReadError as e:
            # `LedgerReadError` is a plain `Exception` on purpose (DW-146), so it
            # must be named: no `except OSError` would ever see it.
            self.journal.append(
                "sweep-decision-open-set-refused",
                ledger=str(ledger),
                reason="ledger-unreadable",
                error=str(e),
            )
            return None
        # `is None`, never falsiness: an empty-but-PRESENT ledger genuinely holds
        # zero open ids, and every adopted build answer SHOULD be screened out by
        # it. Only the three refusals above mean "unknown open work".
        if text is None:
            self.journal.append(
                "sweep-decision-open-set-refused", ledger=str(ledger), reason="ledger-absent"
            )
            return None
        # DW-217's refusal, applied to this screen. The read above SUCCEEDED, which
        # is exactly the case this arm exists for: on the decodable fault class the
        # ledger reads back perfectly, so none of the three arms above fires, and an
        # id an aborted write flipped out of the open set would take a human's
        # recorded `build` answer with it — dropped, announced, and quarantined on
        # disk for the rest of the run. No `error`: nothing faulted here.
        if self._ledger_unfit_to_publish():
            self.journal.append(
                "sweep-decision-open-set-refused", ledger=str(ledger), reason="ledger-in-doubt"
            )
            return None
        return deferredwork.open_ids(text)

    def _materialize_bundles(
        self,
        plan: TriagePlan,
        answers: dict[str, dict[str, Any]],
        *,
        effect_unlanded: frozenset[str],
    ) -> tuple[list[Bundle], bool]:
        """This cycle's bundles, and whether ANY recorded answer was dropped by one
        of the five drop lanes below — `_cycle`'s progress signal.

        Every drop is progress for the same reason (DW-123, widened to the build
        lanes by DW-135): it quarantines the id in `state.sweep_dropped_decisions`,
        so the id stops being bound to a stored answer nothing can act on and a
        later cycle's fresh triage is free to address it. The signal stays finite
        because that same list bounds each id to ONE drop per run — persisted, so
        the bound holds across a pause/resume too (DW-124) — and a given id can
        raise it at most once however many repeat cycles run.

        `effect_unlanded` is `_decisions_phase`'s per-id verdict (DW-200): the ids
        whose `build` answer this run recorded while `record_decision` reported
        writing no `decision:` line, so the ledger holds no entry to build for. It
        is REQUIRED and keyword-only for the reason
        `_return_after_decisions.every_effect_landed` is required — an empty default
        is the optimistic claim, and a new caller would inherit it by forgetting.

        The lane checks the UNION of that argument and
        `state.sweep_unlanded_decisions`, which the phase persists at the moment it
        observes the non-write. The argument alone covers only the frame that
        answered the decision; the persisted half covers the interval between the
        non-write and this drop, in which a stop-and-resume reloads a stored answer
        still saying `build` and re-enters here with an empty argument. Announcing
        the drop clears the id from that list in the same `_save()` that quarantines
        it in `sweep_dropped_decisions`, so an id never sits in both and the verdict
        never becomes a second announcement gate. It is cleared by the drop it
        PRODUCES and by nothing else: an id this lane is not reached for — a later
        cycle's triage stopped raising the decision, or the quarantine above already
        skipped it — keeps its verdict until the run ends, which costs a list entry
        and mints nothing.

        The FIFTH lane (DW-214) answers what `effect_unlanded` structurally cannot.
        That verdict is populated at exactly one site — the interactive
        `if not recorded:` arm — so it speaks only for an answer THIS run recorded
        at a prompt, and says nothing about one adopted from the project store or
        reloaded on a resume. `_ensure_triage`'s cache branch revalidates with
        `expected_open_ids=None`, so a resumed cycle can legally raise a decision
        for an id the ledger no longer holds open, adopt its stored `build` answer
        and spend a whole dev session briefed off a `_write_intent` read that finds
        no entry. So before a stored answer mints a bundle, the ledger's LIVE open
        set is read (`_live_open_ids`) and an id it no longer holds open is dropped
        down this same DW-200 lane — one row, one notify, the same quarantine.

        Lane ORDER is load-bearing in one direction. `effect_unlanded` names a
        NON-WRITE this run observed; the screen names a ledger FACT read just now.
        Where both hold, the older and more specific verdict is what the operator
        should be told, so the screen sits BELOW it and above the `no-intent` lane.

        The read is taken LAZILY and at most ONCE per call — the two locals below
        `bundles` are that cache and its latch — so a cycle with no adopted `build`
        answer reaching the screen takes no read at all, and two candidates share
        one read (and one refusal row, since the fault is cached with it).

        The same screen covers the PLAN's bundles too (DW-252), in the final keep
        loop. The cache branch's `expected_open_ids=None` revalidation admits a
        cached bundle naming an id a rival writer has since retired just as it
        admits a stale decision, and the keep loop screened those bundles only
        against `failed_ids | keep_open_ids` — so a resumed cycle spent a dev
        session on a bundle whose intent document could not find one of its
        entries. A bundle whose ids are not ALL open is dropped WHOLE (the triage
        intent prose was authored for the whole id set, and the adjacent
        `failed-or-escalated-earlier` lane already drops whole bundles on partial
        overlap) under `sweep-bundle-skipped` `reason="entry-not-open"`, naming the
        ids that are not open. It sits AFTER that overlap check so the older rows
        keep precedence, shares the one lazy read and latch above (a refused read
        screens nothing here either), and is a SKIP rather than a decision drop:
        no `drop_cause`, no quarantine, and `answer_dropped` untouched — there is
        no stored answer to release. A cycle whose only bundles were skipped this
        way therefore reports NO progress, so a `--repeat` run stops on
        `no-progress` there rather than re-triaging, and the skipped bundle's
        still-open ids wait for the next `bmad-loop sweep`: the skip deliberately
        errs toward stopping rather than being counted as progress.
        """
        self._emit("pre_materialize_bundles")
        bundles = list(plan.bundles)
        answer_dropped = False
        # The DW-214 screen's lazy read, cached across the loop: `open_screen` is
        # the live open set (or `None`, meaning the read refused and the screen is
        # OFF), and the latch is what distinguishes "not read yet" from "read, and
        # it refused" — a bare `is None` check would re-read on every candidate and
        # write a refusal row per candidate for a fault that is one file's.
        open_screen: set[str] | None = None
        open_screen_read = False
        for decision in plan.decisions:
            answer = answers.get(decision.id)
            # `isinstance` rather than truthiness: `answers`' annotation is a
            # contract this method cannot enforce, and the test suite is the caller
            # that hands it a map directly rather than through `_cycle`. Inside
            # `src/` the only caller IS `_cycle` (a resume re-enters there too), so
            # `_decisions_phase`'s read-site guard covers the production path — but
            # a lane that trusts the annotation aborts materialization on a
            # `.get(...)` the moment anything else supplies the map. A silent skip
            # either way: an unusable answer is journaled where it is read, not
            # once per lane that declines to use it.
            if not isinstance(answer, dict) or answer.get("effect") != "build":
                continue
            if decision.id in self.state.sweep_dropped_decisions:
                continue  # announced dropped earlier this run (see __init__)
            if decision.id in effect_unlanded or decision.id in self.state.sweep_unlanded_decisions:
                # DW-200. The human answered `build`, the answer was persisted and
                # journaled `decision-answered` — and then `record_decision`
                # reported writing no `decision:` line, which it does in exactly the
                # two states that mean the ledger holds no entry for this id (no
                # ledger file, no such entry). Routing on the stored `effect` alone,
                # this lane still built a bundle and spent a dev session briefing it
                # from `_write_intent`'s ledger read — on an entry that is not there.
                # The close lane has refused to claim that since DW-186; this is the
                # build lane's half of the same discipline.
                #
                # A DROP rather than a re-ask, matching the two build-lane drops
                # below: there is no `decision:` line to double-apply, the entry (if
                # a rival writer merely retired it) is left exactly as found, and the
                # quarantine is what makes a later cycle's fresh triage free to
                # address the id. The signal covers the False RETURN only — the
                # `except` arm's run-anyway trade is deliberately untouched, since an
                # unreadable ledger is no evidence the entry is gone.
                #
                # THREE lists, three questions, checked in this order.
                # `sweep_dropped_decisions` one line above is "this drop was already
                # announced", so a replayed cycle neither re-announces it nor revives
                # the bundle. `effect_unlanded` is this run's in-memory verdict, and
                # `state.sweep_unlanded_decisions` is the same verdict on disk — the
                # union above — because the argument is rebuilt empty by every
                # `_decisions_phase` and a resume taken between the non-write and
                # this drop would otherwise re-enter with nothing to refuse on and
                # rebuild the bundle off a stored answer that still says `build`.
                self.journal.append(
                    "sweep-decision-answer-dropped",
                    decision=decision.id,
                    drop_cause="effect-unlanded",
                )
                gates.notify(
                    self.policy,
                    self.run_dir,
                    f"decision {decision.id}: recorded build decision discarded",
                    "its ledger entry was gone when the decision was recorded, so "
                    "there is nothing to build against — see "
                    "`sweep-decision-effect-unavailable` for which state it was",
                )
                # The verdict is CONSUMED by the drop it produced: cleared here, in
                # the same `_save()` the quarantine takes, so the two lists never
                # both hold this id and the verdict list cannot accumulate ids whose
                # drop `sweep_dropped_decisions` already covers. Cleared after the
                # journal row and the notify, never before: the announcement order is
                # the one `_quarantine` documents, and a crash between them must
                # resume into a re-announcement rather than into an id that is in
                # neither list and builds again.
                if decision.id in self.state.sweep_unlanded_decisions:
                    self.state.sweep_unlanded_decisions.remove(decision.id)
                self._quarantine(self.state.sweep_dropped_decisions, decision.id)
                answer_dropped = True  # progress: see this method's docstring
                continue
            # DW-214. The lane above claims one class of unlanded build answer: the
            # ones a `_decisions_phase` in THIS run watched `record_decision` refuse
            # to write a `decision:` line for. Nothing populates that verdict for an
            # answer adopted from the project store, or reloaded from
            # `<run>/decisions.json` on a resume — and the resumed cycle is exactly
            # where the hazard lives, because `_ensure_triage`'s cache branch
            # revalidates with `expected_open_ids=None` and will happily re-raise a
            # decision for an id a rival writer retired since the plan was cached.
            # Routed on the stored `effect` alone, such an answer built a bundle and
            # spent a dev session on an entry `_write_intent`'s ledger read cannot
            # find. So screen the id against the ledger as it stands NOW.
            #
            # Read LAZILY and once: the first candidate to reach here pays for it,
            # a cycle whose answers were all shape-guarded, quarantined or unlanded
            # above pays nothing, and a second candidate reuses the same answer —
            # including a refusal, so one bad ledger writes one row and not one per
            # id. The latch, not `open_screen is None`, is what makes that true.
            if not open_screen_read:
                open_screen, open_screen_read = self._live_open_ids(), True
            # `is not None` GATES the screen: a refused read screens NOTHING and
            # every answer keeps the disposition it had (see `_live_open_ids` for
            # why absence and undecodable bytes are unknown open work rather than
            # zero of it). A resolved-but-EMPTY set is a real answer and screens
            # everything out.
            if open_screen is not None and decision.id not in open_screen:
                # A DROP for the reason the lane above drops: there is no entry to
                # build against, no `decision:` line here to double-apply, and the
                # entry (if a rival writer merely retired it) is left exactly as
                # found. The quarantine is what frees the id — a later cycle's fresh
                # triage is free to address it, and a replayed cycle neither
                # re-announces this nor revives the bundle.
                #
                # `_prune_dropped_pre_answer` is deliberately NOT called: it is
                # keep-open-only by design, and `_prune_pre_answers` retires the
                # store entry at the end of this same cycle anyway, since the id is
                # no longer open and is therefore consumed. Nothing here arms ledger
                # doubt either — that would withhold every bundle in the cycle, far
                # beyond what this refusal is entitled to do.
                self.journal.append(
                    "sweep-decision-answer-dropped",
                    decision=decision.id,
                    drop_cause="entry-not-open",
                )
                gates.notify(
                    self.policy,
                    self.run_dir,
                    f"decision {decision.id}: recorded build decision discarded",
                    "the ledger does not currently hold that entry open, so "
                    "there is nothing to build against — it holds either no such "
                    "entry at all or one that is no longer open",
                )
                self._quarantine(self.state.sweep_dropped_decisions, decision.id)
                answer_dropped = True  # progress: see this method's docstring
                continue
            # ONE spelling of the key for the whole loop body: the lookup, the
            # mismatch record and the note below must name the same string, and
            # `str(answer.get("key"))` stringified a missing key to the literal
            # "None" while the record spelled it "" — and a non-string key to its
            # repr, which `_answer_str` reads as "" instead (DW-141).
            answer_key = _answer_str(answer, "key")
            # `matched` is exactly "an agreeing option was resolved": the helper
            # collapses the two ways that can fail (no such key / a re-authored one)
            # because this lane treats them alike. It tolerates BOTH — a build answer
            # carries its own `intent` payload and can still build from it — and
            # drops only when that payload is missing, a few lines below. The
            # keep-open lane has no payload to fall back on, so it cannot.
            option = self._agreeing_option(decision, answer, answer_key)
            matched = option is not None
            # The stored answer is the PAYLOAD; an agreeing option fills only what
            # the answer omits (`answer or option`, not the reverse). That single
            # expression routes both provenances without a provenance flag:
            # `record_pre_answer` stores the chosen option's full semantics and
            # `validate_triage` requires `intent` on every build option, so a build
            # PRE-answer always carries its own intent and never picks up prose
            # freshly re-authored by a triage the human never read; an IN-RUN
            # answer is written with only key/label/effect/answered_at, so it draws
            # intent and bundle_name from the option — but only an agreeing one.
            intent = _answer_str(answer, "intent") or (option.intent if option else "")
            if not intent:
                # A stale in-run answer: nothing to build from. Dropping it is the
                # only safe action here — where `_apply_decision_effect` landed this
                # decision's ledger line in the cycle that answered it, re-asking or
                # re-applying would double-apply. Since DW-200 the `effect-unlanded`
                # drop above claims one class of unlanded answer before this lane
                # sees it — the ids a `_decisions_phase` reported as False RETURNS,
                # this run or a run this one resumed. That is a narrow claim, not a
                # guarantee that everything arriving here has a ledger line: the
                # unreadable-ledger `except` arm deliberately materializes from the
                # stored answer with no line written, and such an answer reaches this
                # lane whenever its option later stops agreeing. So what arrives is an
                # answer whose triage option has lost its intent, whose `decision:`
                # line is usually on the entry and may not be — and either way a
                # recorded human `build` decision must not vanish on a journal line
                # alone.
                # The ledger entry is untouched, so the next sweep re-triages and
                # re-asks it through `_decisions_phase`.
                # `drop_cause` is a closed FIVE-value enum (`effect-unlanded` and
                # `entry-not-open` above, `no-intent` here, `name-collision` below,
                # `stale-option` in the keep-open lane) so the drop lanes are
                # discriminated by an enum
                # rather than by free text or by a second journal kind (`reason` is
                # deliberately not a benign journal field).
                self.journal.append(
                    "sweep-decision-answer-dropped",
                    decision=decision.id,
                    drop_cause="no-intent",
                )
                gates.notify(
                    self.policy,
                    self.run_dir,
                    f"decision {decision.id}: recorded build decision discarded",
                    "its triage option changed and the stored answer carries no "
                    "intent of its own — the entry stays open for the next sweep",
                )
                self._quarantine(self.state.sweep_dropped_decisions, decision.id)
                answer_dropped = True  # progress: see this method's docstring
                continue
            label = _answer_str(answer, "label") or (option.label if option else "") or "build"
            bundle_name = _answer_str(answer, "bundle_name") or (
                option.bundle_name if option else ""
            )
            # A stored answer's bundle_name never passed `validate_triage` — it was
            # answered out of band against an earlier triage, and a fresh one can
            # renumber or drop the option it named — so this lane was the one route
            # by which a name failing the two option-site gates (#637) still reached
            # `_write_intent` as a directory. Gate it with the same two rules, plus
            # the THIRD rule that site enforces as `duplicate bundle name`: a stored
            # name equal to one already on this list makes both bundles hash to one
            # `_bundle_key` and share one intent directory, so one of them is
            # silently lost. All three by DISCARD rather than by error: the human's
            # build decision is the payload and `decision-<id>` below is the
            # always-legal name it falls back to anyway, so the discard is journaled
            # the way `_normalize_bundle_names`'s repairs are and the sweep proceeds.
            # Why a colliding STORED name is discarded here while the fallback below
            # is SUFFIXED, two remedies for one collision condition: a stored name
            # has somewhere to fall back TO, and falling back is the better repair —
            # it is unvalidated prose carried by an answer whose option may be gone,
            # so a `widen-x-2` variant of it claims a name nothing authored. The
            # fallback has nothing below it, so suffixing is the only repair left.
            if bundle_name and (
                not BUNDLE_NAME_RE.match(bundle_name)
                or safe_segment(bundle_name) != bundle_name
                or any(b.name == bundle_name for b in bundles)
            ):
                self.journal.append(
                    "sweep-bundle-name-discarded",
                    decision=decision.id,
                    original=bundle_name,
                )
                bundle_name = ""
            key = (option.key if option else "") or answer_key or "?"
            name = bundle_name or "decision-" + decision.id.lower()
            # `decision-<id>` READS like a reserved namespace and is not one:
            # `validate_triage` builds its duplicate-name set from plan bundle
            # names and build-option `bundle_name`s only, so a triage plan may
            # legally author a bundle literally named `decision-dw-118` and
            # nothing ever compares this fallback against it. Downstream,
            # `_bundle_key` is a pure function of the name, so two same-named
            # `Bundle`s become ONE task: `_run_bundle` returns early on a
            # terminal task, or writes the second's `intent.md` over the first's
            # under the same dirname, and the human's decision bundle disappears
            # without a record. Reserving the prefix upstream was rejected (it
            # changes the triage-plan contract, escalates one unlucky
            # LLM-authored name into a whole-plan rejection, and still misses a
            # STORED name shaped `decision-<other-id>`, which never passes
            # `validate_triage` at all), so uniqueness is re-established here —
            # the one site where validated plan names, validated option names,
            # unvalidated stored-answer names and the fallback all meet. The
            # taken set is recomputed per decision, never snapshotted before the
            # loop: it must cover the decision bundles appended by earlier
            # iterations, which collide with each other the same way.
            taken = {b.name for b in bundles}
            if name in taken:
                for attempt in range(2, 10):
                    candidate = f"{name}-{attempt}"
                    if candidate not in taken:
                        # `name=` so the record stands on its own, the way its
                        # sibling `sweep-bundle-name-discarded` carries `original=`:
                        # without it the resulting name has to be re-derived by hand
                        # from the id and the suffix.
                        self.journal.append(
                            "sweep-bundle-name-deduped",
                            decision=decision.id,
                            attempt=attempt,
                            name=candidate,
                        )
                        name = candidate
                        break
                else:
                    # The one point in NAME ASSIGNMENT at which a buildable stored
                    # answer yields no bundle — a naming impossibility, not a
                    # mismatch disposition, and bounded so the loop is provably
                    # finite. (Scoped to this step deliberately: an already-named
                    # decision bundle can still be removed further down by the
                    # failed/keep-open skip or by the max_bundles truncation.) Loud
                    # on both surfaces, like the no-intent drop it shares a kind
                    # with.
                    self.journal.append(
                        "sweep-decision-answer-dropped",
                        decision=decision.id,
                        drop_cause="name-collision",
                    )
                    gates.notify(
                        self.policy,
                        self.run_dir,
                        f"decision {decision.id}: recorded build decision discarded",
                        f"its bundle could not be given a name unique among this "
                        f"cycle's bundles ({name} and every -2..-9 suffix are "
                        "taken) — the entry stays open for the next sweep",
                    )
                    self._quarantine(self.state.sweep_dropped_decisions, decision.id)
                    answer_dropped = True  # progress: see this method's docstring
                    continue
            bundles.append(
                Bundle(
                    name=name,
                    dw_ids=(decision.id,),
                    intent=intent,
                    decision_note=(
                        f"The human chose option {key} ({label}) for the "
                        f"question: {decision.question}"
                        if matched
                        # Never quote `decision.question` here: the option this
                        # answer names has since been re-authored, so the question
                        # now on file is not the one the human answered.
                        else f"The human chose option {key} ({label}) against an "
                        f"earlier triage of {decision.id}, whose options have "
                        "since changed. The stored answer's own intent above is "
                        "the contract; the question now on file is not the one "
                        "it answered."
                    ),
                )
            )
        # ids a prior bundle already failed on: re-triaging them would rebuild
        # the same hopeless bundle every repeat cycle (and a cached build-effect
        # decision answer would re-materialize its bundle each cycle)
        failed_ids = {
            i
            for t in self.state.tasks.values()
            if t.story_key.startswith("dw") and t.phase in (Phase.DEFERRED, Phase.ESCALATED)
            for i in t.dw_ids
        }
        # ids a human explicitly chose to keep open: a later triage must not
        # override that answer (bundle dev sessions mark their dw_ids done). Held to
        # the SAME agreement test the build lane above runs (DW-123): this set is
        # read straight off `answers`, whose entries outlive the triage they were
        # answered against, so an unresolved `effect == "keep-open"` let a stale
        # answer suppress an overlapping bundle — journaled only as a
        # `human-chose-keep-open` skip, which reads as the human's decision on a
        # question this cycle never asked.
        #
        # DW-133 proposed gating the stale-option drop below on overlap with THIS
        # cycle's bundles. REFUTED (2026-09-06, human-resolved) — do not
        # re-propose. Two placements are possible and both are wrong:
        #
        # At the drop itself the gate is UNREACHABLE, so it buys nothing.
        # `validate_triage`'s `claim()` (see :178) records every id in one `seen`
        # map and errors on "appears in both", so `plan.bundles` and
        # `plan.decisions` are disjoint by validation; the drop is reached only
        # when `by_id.get(dw_id)` is not None — the id IS in `decisions`, hence in
        # no plan bundle — and a keep-open answer mints no decision bundle of its
        # own (that needs `effect == "build"`, which this lane's own guard
        # excludes). Measured: with the condition replaced by a `raise`, the whole
        # of tests/test_sweep.py passes — it never once fires.
        #
        # Hoisted ABOVE the `decision is None` arm it stops being a no-op and
        # starts doing harm, since that arm is exactly where a kept answer DOES
        # overlap a bundle: it suppresses that bundle, which is what keep-open
        # means. Measured: three tests red, `test_repeat_keep_open_answer_blocks_rebundle`
        # among them — the gate breaks legitimate suppression rather than the drop.
        #
        # Underneath both: the drop's forward-looking timing is load-bearing BY
        # DESIGN. It must fire in the cycle that PROVES the answer stale — where
        # the id is in `decisions` and so in no bundle — so that a LATER cycle's
        # bundle is not silently suppressed. `tests/test_sweep.py`'s
        # `test_keep_open_answer_whose_option_was_re_authored_stops_suppressing_bundles`
        # is the shape to keep in view: its cycle 2 holds DW-1 in `decisions` with
        # no bundles (where the drop must fire) and only cycle 3 bundles DW-1, so
        # any rule keyed on this cycle's bundles can never see them together.
        by_id = {d.id: d for d in plan.decisions}
        keep_open_ids: set[str] = set()
        for dw_id, answer in answers.items():
            # Shape-guarded for the same reason the build lane above is.
            if not isinstance(answer, dict) or answer.get("effect") != "keep-open":
                continue
            if dw_id in self.state.sweep_dropped_decisions:
                continue  # announced dropped earlier this run (see __init__)
            decision = by_id.get(dw_id)
            if decision is None:
                # No decision for this id THIS cycle — the fresh triage bundled or
                # closed it directly instead of re-asking. There is no option to
                # disagree with, so the answer is the only record of the human's
                # choice and it stands: suppressing the bundle is exactly what
                # keep-open means.
                keep_open_ids.add(dw_id)
                continue
            answer_key = _answer_str(answer, "key")
            if self._agreeing_option(decision, answer, answer_key) is not None:
                keep_open_ids.add(dw_id)
                continue
            # Unlike the build lane, a keep-open answer has no payload beyond
            # "keep-open" itself, so without a currently-resolvable, agreeing option
            # there is nothing left to trust and the answer is dropped. Hence a
            # `drop_cause` OF ITS OWN covering both failures — a renumbered option (which wrote
            # a mismatch record just now) and a vanished one (which could not) —
            # rather than one named for the mismatch alone. Dropping is deliberately
            # the loud direction: honouring a stale keep-open answer silently skips
            # work the human never protected, while dropping it is journaled and
            # notified. What this drop does that the build lanes' do not is UNBLOCK
            # the id: a keep-open answer actively suppresses bundles, so removing it
            # makes the id eligible for a bundle a later valid triage cycle can run
            # and close the entry with, where a dropped build answer simply leaves
            # the entry open to be re-asked. Both count as repeat progress (DW-135;
            # this method's docstring says why). The
            # RUN-LOCAL record is what survives — the answer stays auditable in
            # `<run>/decisions.json` and the ledger line `_apply_decision_effect`
            # wrote is unchanged — while an out-of-band pre-answer in the PROJECT
            # store is pruned by the drop itself, below (DW-143): waiting for
            # `_prune_pre_answers` to retire it once a later bundle closed the entry
            # never came due while triage kept re-asking the id as a decision, so
            # every new run re-read the same stale answer and re-dropped it.
            self.journal.append(
                "sweep-decision-answer-dropped",
                decision=dw_id,
                drop_cause="stale-option",
            )
            # Which of the two failures fired, named rather than left to the
            # journal: the notify is the surface an operator actually reads, and
            # "changed" is wrong for a key this triage simply does not offer.
            fate = (
                "is gone from this cycle's triage"
                if decision.option(answer_key) is None
                else "has been re-authored since"
            )
            gates.notify(
                self.policy,
                self.run_dir,
                f"decision {dw_id}: recorded keep-open decision discarded",
                f"the option it answered ({answer_key}) {fate}, so the keep-open "
                f"protection is discarded and {dw_id} is eligible for bundling again",
            )
            self._quarantine(self.state.sweep_dropped_decisions, dw_id)
            # After the row, the notify and the quarantine — announce-then-persist,
            # so a crash mid-drop resumes into the DW-124 skip rather than into a
            # silent removal (the helper's docstring has the full argument). Keep-
            # open only: the build lanes' `no-intent`/`name-collision` drops leave
            # their stored answer alone, since it still carries a payload to re-ask
            # against. `<run>/decisions.json` and the ledger are untouched either
            # way — only the PROJECT store entry goes, and only while it is still
            # THIS answer: a replacement a human recorded out of band since this
            # run last read the store is not the value being dropped, and survives.
            self._prune_dropped_pre_answer(dw_id, "stale-option", answer)
            answer_dropped = True
        kept = []
        for b in bundles:
            overlap = sorted(set(b.dw_ids) & (failed_ids | keep_open_ids))
            if overlap:
                self.journal.append(
                    "sweep-bundle-skipped",
                    name=b.name,
                    dw_ids=overlap,
                    reason=(
                        "failed-or-escalated-earlier"
                        if set(b.dw_ids) & failed_ids
                        else "human-chose-keep-open"
                    ),
                )
                continue
            # DW-252: every bundle that reaches here — plan-authored or minted
            # from a decision — must name only ids the ledger holds open NOW. The
            # same lazy read and latch as the DW-214 lane, so a cycle whose
            # decisions already paid for the read pays nothing more, and a refused
            # read (`None`) screens NOTHING. Dropped whole, never trimmed, and a
            # skip rather than a drop: see the docstring.
            if not open_screen_read:
                open_screen, open_screen_read = self._live_open_ids(), True
            if open_screen is not None:
                not_open = sorted(set(b.dw_ids) - open_screen)
                if not_open:
                    self.journal.append(
                        "sweep-bundle-skipped",
                        name=b.name,
                        dw_ids=not_open,
                        reason="entry-not-open",
                    )
                    continue
            kept.append(b)
        bundles = kept
        if len(bundles) > self.max_bundles:
            dropped = [b.name for b in bundles[self.max_bundles :]]
            self.journal.append("sweep-bundles-truncated", dropped=dropped)
            bundles = bundles[: self.max_bundles]
        self._emit("post_materialize_bundles")
        return bundles, answer_dropped

    def _read_intent_ledger(self) -> str | None:
        """The bare ledger read behind a bundle intent document; `None` is
        absence, kept distinct so `_ensure_bundle_intent` can report it as
        `ledger-absent` rather than as every entry missing.

        REPAIR/WRITE (DW-146): these bytes become the bundle intent file a
        session is dispatched on — an empty one would brief the session on
        nothing at all. `LedgerReadError`, including the OS-read subclass
        `LedgerReadFault` (DW-279), PROPAGATES; failure handling is unchanged for
        `_run_bundle` (DW-197's accepted residual); `_ensure_bundle_intent` is the
        one caller that catches them, and it takes the read through here so the
        catch covers the ledger alone and not the intent file's own I/O. A second
        accepted residual sits beside that one since DW-252: `_run_bundle` calls
        `_write_intent` bare, so a rival write that retires an entry between the
        keep-loop screen's read and this one raises `MissingLedgerEntriesError`
        out of the run — crashed, with no journal row — where the old code briefed
        a thin document."""
        return deferredwork.read_for_write(self.workspace.paths.deferred_work)

    def _write_intent(self, bundle: Bundle, dirname: str, *, text: str | None = None) -> Path:
        """Render `bundle`'s intent document under `bundles/<dirname>/` and return
        its path. `text` is the ledger text to reproduce entries from; `None`
        reads it here through `_read_intent_ledger`.

        Refuses with `MissingLedgerEntriesError` BEFORE any side effect when a
        bundle id has no ledger entry at all (DW-252): the document would carry an
        empty "Ledger entries (verbatim)" section for that id and a dev session
        would be spent on it anyway. Missing means no entry PARSED for the id; a
        present-but-closed entry is still emitted verbatim, since the caller — a
        `_run_bundle` on a fresh plan, or a regeneration of a persisted task —
        may legitimately be briefing on work the ledger has since retired.

        The write is confined to the project root (#593, DW-269): a link planted
        at any directory component below the project root (`.bmad-loop/`,
        `runs/`, the run dir, `bundles/` or `bundles/<dirname>/`) refuses with
        `UnconfinedWriteError` rather than landing the document outside the
        project. That refusal is an `OSError` and PROPAGATES like any other write
        fault here — no degrade arm, by design (DW-243): the document's own write
        faults must never be misreported as a ledger fault."""
        if text is None:
            text = self._read_intent_ledger() or ""
        entries = {e.id: e for e in deferredwork.parse_ledger(text)}
        missing = tuple(i for i in bundle.dw_ids if i not in entries)
        if missing:
            raise MissingLedgerEntriesError(missing)
        blocks = [entries[i].body.rstrip() for i in bundle.dw_ids]
        lines = [
            f"# Deferred-work bundle: {bundle.name}",
            "",
            f"bundle_name: {bundle.name}",
            _INTENT_DW_IDS_PREFIX + ", ".join(bundle.dw_ids),
            "",
            "## Intent",
            "",
            bundle.intent,
        ]
        if bundle.decision_note:
            lines += ["", "## Human decision", "", bundle.decision_note]
        lines += ["", "## Ledger entries (verbatim)", "", "\n\n".join(blocks), ""]
        path = self.run_dir / "bundles" / dirname / "intent.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Surrogates are neutralized over the whole document, not per field: the
        # triage-authored `intent`/`decision_note` are the ones that can revive one
        # (#329), but a document-wide pass covers whatever prose is added here
        # later. Line breaks are deliberately *kept* — this file is markdown, so
        # `_one_line`'s collapse would be damage, and the ledger blocks are read
        # back from a strict-UTF-8 file and so pass through byte-unchanged.
        # Confined against the PROJECT that owns the run dir, never
        # `self.workspace.root` (`_decisions_phase` says why): the `mkdir` above
        # accepts a symlink-to-a-directory at any component, so it is the
        # anchored walk here that refuses a planted parent.
        atomic_write_text_confined(
            path,
            neutralize_surrogates("\n".join(lines)),
            confine_root=_project_of_run_dir(self.run_dir),
        )
        return path

    def _bundle_intent_reason(self, task: StoryTask) -> str | None:
        """Grade the persisted intent document against the task that owns it.
        Returns ``None`` to reuse it untouched, or the reason
        `_ensure_bundle_intent` must regenerate: ``"missing"`` (no `bundle_file`,
        or it is not a file), ``"dw-ids-mismatch"`` (the document's ``dw_ids:``
        line names a different SET than `task.dw_ids`, or carries no such line at
        all), ``"unreadable"`` (the read faulted or the bytes would not decode).

        DW-164: `_run_bundle` writes `task.bundle_file` and only then `_save()`s
        the adopted ids, so a crash between them leaves the persisted ids OLD and
        the document NEW. Re-ordering the two writes does not close that hole, it
        only inverts it — persisted ids NEW, document OLD — and both shapes pair a
        task with a document naming other ids. Grading the document against
        `task.dw_ids` (the field the ledger close, the key dedupe and the dev
        prompt all key on) is TOTAL over both, and the degraded rebuild it triggers
        is exactly the recovery `_ensure_bundle_intent` already exists to perform.

        An EMPTY `task.dw_ids` is deliberately NOT an authority: that is the
        pre-`dw_ids` `state.json` shape, and grading a real document against it
        would trade the bundle's actual brief for a degraded one naming nothing.
        Such a task keeps whatever document it has.

        Bundle identity is SET equality here, as `_bundle_name_for` and
        `_run_bundle` already define it, so a `_write_intent` line whose ids are
        merely reordered still agrees."""
        if not task.bundle_file:
            return "missing"
        path = Path(task.bundle_file)
        if not path.is_file():
            return "missing"
        if not task.dw_ids:
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return "unreadable"
        for line in text.splitlines():
            if not line.startswith(_INTENT_DW_IDS_PREFIX):
                continue
            rest = line[len(_INTENT_DW_IDS_PREFIX) :]
            found = {part.strip() for part in rest.split(",") if part.strip()}
            return None if found == set(task.dw_ids) else "dw-ids-mismatch"
        return "dw-ids-mismatch"

    def _pause_on_intent_refusal(
        self, task: StoryTask, reason: str, headline: str, detail: str
    ) -> NoReturn:
        """The tail every regeneration-site refusal in `_ensure_bundle_intent`
        ends in (DW-243/252): clear the task's baseline triple, save, notify with
        the RESUME route, and raise `RunPaused` at the story gate on the task.
        The save precedes the notify (DW-631) so a host loss inside a slow notify
        command cannot leave the stale baseline on disk. The arm's journal row is
        written by the arm, before this. The `_ensure_migration` duplicate-ids
        pause is the template, and it too saves before it notifies (DW-632).

        `gates.notify` directly, never `_notify_ledger_repair`: that helper steers
        to a fresh `bmad-loop sweep`, which is the wrong route for a run that is
        paused and resumable — following it abandons this run's in-flight task.

        Clearing the baseline triple is safe and necessary: the recovery pass has
        already rolled the attempt back before regeneration ran (or the task never
        held one), so nothing of ours is outstanding, and a stale baseline left
        behind would name the PRE-repair tree — the next env-fault's `_safe_reset`
        would rewind to it and destroy the operator's repair commit (see the
        `_ensure_migration` invariant comment). The next dispatch re-stamps HEAD.

        PAUSE_STORY_GATE, not PAUSE_ESCALATION: the task stays PENDING, and every
        escalation action requires Phase.ESCALATED, so an escalation stage would
        offer only actions that must fail. The gate stage's single action is
        "resume", which is the whole remedy once the ledger is repaired."""
        task.baseline_commit = None
        task.baseline_untracked = None
        task.baseline_artifacts = None
        self._save()
        gates.notify(
            self.policy,
            self.run_dir,
            headline,
            f"{detail} — then `bmad-loop resume {self.state.run_id}`",
        )
        raise RunPaused(reason, PAUSE_STORY_GATE, task.story_key)

    def _pause_for_bundle_close_repair(
        self,
        task: StoryTask,
        ledger: Path,
        fault: deferredwork.LedgerReadError | OSError,
        *,
        site: str,
        dw_ids: list[str],
        operation: Literal["bundle-close", "harvested-deferral-append"] = "bundle-close",
    ) -> NoReturn:
        """Pause a sweep bundle over a ledger its terminal write could not read.

        Bundle-close mutators (DW-280) and the terminal post-merge harvested
        append (DW-286) share ``sweep-bundle-close-refused``, the RESUME route,
        and a story-gate pause. The operation argument keeps both the transient
        notice and durable pause reason truthful while ``site`` remains the
        machine-readable discriminator.

        `fault` is the mutator's own exception, not its text, so the row keeps
        the classification `LedgerReadFault` (DW-279) exists to carry: an OS
        metadata/text-read refusal (`EACCES`, `EIO`, a vanished mount) journals
        `reason="ledger-inaccessible"` and steers the operator at the path's
        permissions or storage, where undecodable bytes journal
        `reason="ledger-unreadable"` and steer at the UTF-8 — the same two tokens
        and the same repairs `sweep-cycle-ledger-refused` and
        `sweep-preanswer-prune-refused` split. A `LedgerReadFault` is tested
        AHEAD of the parent class, as the read contract requires, and its
        `OSError` cause is what the token is read from: the wrapper alone, with
        no chained `OSError`, is treated as the decode arm rather than guessed
        at. The terminal harvest carry's pre-read may hand over a RAW `OSError`
        (its `read_for_write` is not wrapped), which is the OS arm outright.
        `error` is the fault's attributed text either way
        (`engine._ledger_fault_text`), which already names the ledger path and,
        for the OS arm, the `OSError` class and errno.

        The close sites are `_close_bundle_ledger_when_spec_status` (the
        accepted-dev close and review-leg reclose) and the sweep half of
        `_carry_isolated_ledger_writes`. Each is a bare
        `deferredwork.mark_done_many_reopenable`, and every mutator takes its own
        locked `read_for_write` ahead of every write, so a `LedgerReadError` from
        the call itself — including `LedgerReadFault` for OS metadata/text-read
        faults since DW-279 — proves nothing flipped: the pause costs no work.
        The terminal harvest carry also arrives here from the engine dispatch at
        either its pre-read or locked-append site. The direct pre-terminal defer
        carry deliberately stays on the engine escalation route.

        NOT `_pause_on_intent_refusal`: that tail clears the task's baseline pair,
        which is right for a task whose attempt was already rolled back and wrong
        here — an accepted dev attempt still owns its baseline, and the resume
        re-drives from it. NOT the engine's `_pause_for_ledger_repair` either: its
        `ledger-read-refused` row is the engine's inventory, and the sweep carries
        its own refusal vocabulary (`sweep-bundle-close-carry-refused` beside it).
        `gates.notify` directly, never `_notify_ledger_repair`: that helper steers
        to a fresh `bmad-loop sweep`, which abandons this run's in-flight task.

        PAUSE_STORY_GATE, not PAUSE_ESCALATION, for the reason `_pause_on_intent_refusal`
        gives: every escalation action requires Phase.ESCALATED, which none of the
        affected tasks are (DEV_VERIFY, REVIEW_VERIFY, DONE), and the gate
        stage's single action is "resume", which is the whole remedy once the
        ledger reads again. `runs.unreadable_sweep_ledger` fronts that resume for
        the MAIN checkout's ledger — the in-place sites and the carry; under
        `scm.isolation = "worktree"` the two close sites write the unit worktree's
        copy (`self.workspace.paths.deferred_work`), which the notice names via
        `error` and the gate does not probe, so an unrepaired copy simply
        re-pauses here on resume. With the phase untouched the existing resume arms redo the
        close: at DEV_VERIFY, `_recover_inflight_bundle`'s accepted-session arm
        re-enters `_resume_after_dev_verify` → `_post_dev_accepted_sync` and the
        close re-drives with no session spent; at DONE with the latch left False,
        `Engine._replay_unlatched_ledger_carries` re-runs the whole carry hook
        ahead of `_loop`; at REVIEW_VERIFY the sweep has no `_resumable_session`
        arm, so the pause takes its restart arm — `_rollback_or_pause` resets the
        attempt to baseline (rollback policy governing) and the bundle is
        re-driven from dev, whose accepted close then lands. That last is the
        pre-existing sweep resume shape, not widened here. A terminal harvested
        append pauses at DONE and replays through the same unlatched-carry
        pre-pass, which appends before attempting the close again."""
        inaccessible = isinstance(fault, OSError) or (
            isinstance(fault, deferredwork.LedgerReadFault) and isinstance(fault.__cause__, OSError)
        )
        error = _ledger_fault_text(ledger, fault)
        self.journal.append(
            "sweep-bundle-close-refused",
            story_key=task.story_key,
            dw_ids=list(dw_ids),
            site=site,
            ledger=str(ledger),
            reason="ledger-inaccessible" if inaccessible else "ledger-unreadable",
            error=error,
        )
        ids = ", ".join(dw_ids)
        # `error` already begins with the ledger's path, so neither string names
        # the path a second time (the engine's `_pause_for_ledger_repair` does the
        # same). One wording per operation, no per-site branch; the only other
        # fork is the fault class, so the remediation matches the refusal — a
        # permissions or storage repair is not a UTF-8 one. No "COMMIT the fix"
        # steer, unlike
        # `_pause_on_intent_refusal`: at the accepted-dev site the session's
        # uncommitted work sits beside the ledger, and a whole-tree commit by hand
        # would swallow it under the repair. The bundle's own commit carries a
        # tracked ledger's repair once it lands. `error` is folded to one segment
        # of its line in the notice only (DW-417): the row above keeps it raw, and
        # the persisted RunPaused reason below is not an ATTENTION line.
        if inaccessible:
            headline = "deferred-work ledger inaccessible"
            verb = "read"
            diagnosis = "the ledger could not be read"
            repair = (
                "Repair the ledger's path, permissions or storage by hand (the "
                "orchestrator must be able to read it)"
            )
        else:
            headline = "deferred-work ledger unreadable"
            verb = "decode"
            diagnosis = "the ledger could not be decoded"
            repair = "Repair the ledger by hand (it must be valid UTF-8)"
        if operation == "harvested-deferral-append":
            attempted = "publish a harvested-deferral append"
            resume_detail = (
                "the harvested-deferral append and then the isolated bundle close "
                "with no session spent"
            )
            paused_operation = "harvested-deferral append"
        else:
            attempted = (
                f"publish a bundle close for {ids} "
                "(a close, or a re-assertion of one after review)"
            )
            resume_detail = (
                "the recorded dev result at the accepted-dev close and the isolated "
                "carry with no session spent, and restarting the bundle from dev at "
                "the review-leg reclose, rollback policy governing"
            )
            paused_operation = f"bundle close for {ids}"
        notice = (
            f"**ACTION REQUIRED — {headline}**\n"
            f"Bundle **{task.story_key}** was about to {attempted}, but the "
            f"orchestrator could not {verb} the deferred-work ledger to publish it: "
            f"{gates.notice_line(error)}.\n"
            f"This write did not land and no work was discarded. {repair}"
        )
        gates.notify(
            self.policy,
            self.run_dir,
            f"ACTION REQUIRED: repair the deferred-work ledger for {task.story_key}",
            f"{notice} — then `bmad-loop resume {self.state.run_id}`, which re-drives "
            f"{resume_detail}",
            multiline=True,
        )
        self._save()
        # The persisted reason (`state.paused_reason`, `run-paused`, the status
        # summary) carries the same diagnosis as the notice: an operator reading
        # only these surfaces must not be told to repair encoding that is fine.
        raise RunPaused(
            f"bundle {task.story_key}: its {paused_operation} could not be "
            f"published because {diagnosis} ({error}); repair the ledger by hand, "
            "then resume",
            PAUSE_STORY_GATE,
            task.story_key,
        )

    def _pause_for_harvest_carry_repair(
        self,
        task: StoryTask,
        ledger: Path,
        fault: deferredwork.LedgerReadError | OSError,
        *,
        site: str,
        terminal_composite: bool,
    ) -> NoReturn:
        """Use the sweep repair gate only for the terminal composite carry."""
        if not terminal_composite:
            super()._pause_for_harvest_carry_repair(
                task,
                ledger,
                fault,
                site=site,
                terminal_composite=terminal_composite,
            )
        self._pause_for_bundle_close_repair(
            task,
            ledger,
            fault,
            site=site,
            dw_ids=[],
            operation="harvested-deferral-append",
        )

    def _ensure_bundle_intent(self, task: StoryTask) -> bool:
        """Guarantee a recovered bundle has the intent file its dev prompt points
        at, and that the file it points at is the one for THIS task's ids. The
        rendered intent.md persists in the run dir and the prompt consumes nothing
        else from the plan, so the normal case is to reuse it untouched. Returns
        `True` when a usable intent document is on disk for the task.

        Only when `_bundle_intent_reason` rejects it — gone, unreadable, or naming
        other ids — do we rebuild a degraded one from the task itself. The triage
        session's authored intent prose is the single unrecoverable piece; the
        verbatim ledger entries _write_intent re-attaches carry the actual work, so
        say plainly that they are now the contract.

        The regeneration's ledger read is CAUGHT here (DW-243), and only the
        ledger read: `_read_intent_ledger` is split out of `_write_intent` so an
        `OSError` from the intent file's own `mkdir`/`atomic_write_text_confined`
        still propagates as before. Undecodable bytes (`LedgerReadError`) and an
        `OSError` from the read journal `sweep-intent-ledger-refused` under the
        existing pair of tokens (`ledger-unreadable`, `ledger-inaccessible`) and
        then PAUSE the run through `_pause_on_intent_refusal`. Bare, the read
        crashed the resume at this exact site, ahead of any cycle gate. A pause,
        deliberately not a stop and not a doubt latch: `_finish_inflight_bundles`
        stays ungated, and a stop can never keep the "re-driven on the next
        resume" promise — `Engine._run_inner` persists `_loop`'s return as
        `finished`, which `bmad-loop resume` refuses outright. `RunPaused` leaves
        the run un-finished with `paused_*` set, which is exactly what
        `cmd_resume` accepts once `runs.unreadable_sweep_ledger` reads the
        repaired ledger.

        A READABLE ledger that lacks an entry for one of the task's ids is the
        other refusal (DW-252): `_write_intent` raises `MissingLedgerEntriesError`
        before creating anything, and this method journals
        `sweep-intent-regen-refused` (`reason="entry-missing"`; an ABSENT ledger
        takes the same kind under `reason="ledger-absent"`, naming the task's
        ids, so the operator is told to restore the file rather than entries in
        a file that is not there) and pauses the same way, with `task.bundle_file`
        and the phase exactly as they were. Pause rather than announce-and-strand:
        a stranded task beside a recovery pass that went on into fresh triage
        could have its name overwritten by a same-name bundle and its ids
        re-adopted; pausing ends the pass, so no name-reservation or ownership
        rule is needed. Every refusal raises; a `True` return is the only way
        out."""
        reason = self._bundle_intent_reason(task)
        if reason is None:
            return True
        match = BUNDLE_KEY_RE.match(task.story_key)
        if match is None:  # pragma: no cover - callers filter on BUNDLE_KEY_RE
            return True
        cycle = int(match.group(1)) if match.group(1) else 1
        name = match.group(2)
        bundle = Bundle(
            name=name,
            dw_ids=tuple(task.dw_ids),
            intent=(
                "Resolve the deferred-work entries reproduced below. This bundle's "
                "original triage intent did not survive the run it was written in, "
                "so the verbatim ledger entries are the authoritative statement of "
                "the work."
            ),
        )
        dirname = name if cycle == 1 else f"c{cycle}-{name}"
        ledger = self.workspace.paths.deferred_work
        try:
            text = self._read_intent_ledger()
        except (OSError, deferredwork.LedgerReadFault) as e:
            if isinstance(e, deferredwork.LedgerReadFault) and isinstance(e.__cause__, OSError):
                e = e.__cause__  # Preserve the original OS attribution.
            # The class NAME rides beside the message: "[Errno 13] Permission
            # denied" alone does not say which refusal it was.
            self.journal.append(
                "sweep-intent-ledger-refused",
                story_key=task.story_key,
                ledger=str(ledger),
                reason="ledger-inaccessible",
                error=f"{e.__class__.__name__}: {e}",
            )
            self._pause_on_intent_refusal(
                task,
                f"bundle {task.story_key}: its intent document must be regenerated "
                f"off the deferred-work ledger, and {ledger} could not be read "
                f"({e.__class__.__name__}: {e}); repair the ledger by hand and COMMIT "
                "the fix, then resume",
                f"bundle {task.story_key}: intent document not regenerated",
                f"the deferred-work ledger {ledger} could not be read "
                f"({e.__class__.__name__}: {e}); repair it by hand and COMMIT the fix",
            )
        except deferredwork.LedgerReadError as e:
            # A plain `Exception` on purpose (DW-146), so it must be named: no
            # `except OSError` would ever see it. Same row shape as
            # `_read_cycle_ledger`: the decode detail is the message itself.
            self.journal.append(
                "sweep-intent-ledger-refused",
                story_key=task.story_key,
                ledger=str(ledger),
                reason="ledger-unreadable",
                error=str(e),
            )
            self._pause_on_intent_refusal(
                task,
                f"bundle {task.story_key}: its intent document must be regenerated "
                f"off the deferred-work ledger, and {ledger} could not be decoded "
                f"({e}); repair the ledger by hand and COMMIT the fix, then resume",
                f"bundle {task.story_key}: intent document not regenerated",
                f"the deferred-work ledger {ledger} could not be decoded ({e}); "
                "repair it by hand and COMMIT the fix",
            )
        if text is None:
            # ABSENT, kept apart from "every entry missing": `or ""` here would
            # name each of the task's ids as missing and tell the operator to
            # restore entries in a file that does not exist. Same kind as the
            # missing-entries arm below, under its own `reason` token.
            self.journal.append(
                "sweep-intent-regen-refused",
                story_key=task.story_key,
                dw_ids=list(task.dw_ids),
                reason="ledger-absent",
            )
            self._pause_on_intent_refusal(
                task,
                f"bundle {task.story_key}: its intent document must be regenerated "
                f"off the deferred-work ledger, and the ledger is absent at {ledger}; "
                "restore the file and COMMIT the fix, then resume",
                f"bundle {task.story_key}: intent document not regenerated",
                f"the deferred-work ledger is absent at {ledger}, so the bundle is "
                "left in flight and not dispatched; restore the file and COMMIT the "
                "fix to re-drive it",
            )
        try:
            task.bundle_file = str(self._write_intent(bundle, dirname, text=text))
        except MissingLedgerEntriesError as e:
            self.journal.append(
                "sweep-intent-regen-refused",
                story_key=task.story_key,
                dw_ids=list(e.ids),
                reason="entry-missing",
            )
            missing = ", ".join(e.ids)
            self._pause_on_intent_refusal(
                task,
                f"bundle {task.story_key}: its intent document must be regenerated "
                f"off the deferred-work ledger, which holds no entry for {missing}; "
                "restore the entries and COMMIT the fix, then resume",
                f"bundle {task.story_key}: intent document not regenerated",
                f"the deferred-work ledger holds no entry for {missing}, so the "
                "bundle is left in flight and not dispatched; restore the entries "
                "and COMMIT the fix to re-drive it",
            )
        self.journal.append(
            "sweep-intent-regenerated",
            story_key=task.story_key,
            dw_ids=list(task.dw_ids),
            path=task.bundle_file,
            # `regen_cause`, not `reason`: `diagnostics._JOURNAL_DROP_FIELDS` holds
            # `reason` as free text and renders it as a presence boolean, which
            # would defeat this field's whole purpose. Closed-slug siblings in
            # this file (`drop_cause`) use the same convention for the same reason.
            regen_cause=reason,
        )
        return True

    # ------------------------------------------------------ override seams

    def _dispatched_spec_for_attempt(self, task: StoryTask) -> str | None:
        """Sweep dispatch owns intent.md, never an accepted bundle spec."""
        return None

    def _requires_dispatched_spec_snapshot(self, task: StoryTask, prompt: str) -> bool:
        """Keep explicit bundle-spec routing separate from recovery ownership.

        Repair and patch-restore prompts name the accepted spec so deterministic
        read-back follows it, but Sweep still owns ``intent.md`` as its dispatched
        input and must never promote that result artifact into attempt ownership.
        """
        return False

    def _retains_dispatched_spec_snapshot_on_repair(self) -> bool:
        """Sweep repairs remain owned by intent.md, not the accepted spec."""
        return False

    def _dev_prompt(self, task: StoryTask, feedback: Path | None) -> str:
        return self._generic_bundle_prompt(task, feedback)

    def _v7_sweep(self) -> bool:
        """Whether this sweep runs on a BMAD v7 project. The ledger and the bundle
        plans then live in the initiative folder (``output_folder`` when no
        initiative is active), there is no sprint board, and build-auto finishes a
        plan at ``built``."""
        return self.paths.era == "v7"

    # ----------------------------------------------------- v7: no sprint board
    # A sweep persists no source of its own (`RunState.source` keeps its
    # "sprint-status" default), so the sprint-board seams key on the era here.
    # `Engine.__init__` builds the source before `__init__` below runs, so these
    # read `self.paths`, which it has already set.

    def _make_work_source(self) -> WorkSource:
        if self._v7_sweep():
            return NoBoardWorkSource(self.state.source)
        return super()._make_work_source()

    def _has_sprint_board(self) -> bool:
        return not self._v7_sweep() and super()._has_sprint_board()

    def _sprint_board_instruction(self) -> str:
        """No board sentence in a v7 sweep's review prompt: there is no board.
        Empty also drops the review hand-back redirect gated on it."""
        if self._v7_sweep():
            return ""
        return super()._sprint_board_instruction()

    def _session_success_statuses(self, role: str, label: str | None) -> tuple[str, ...]:
        """On v7 a bundle's dev and review sessions end at ``built`` (or ``done``
        on a plan a human accepted); see :meth:`_bundle_success_statuses`."""
        if self._v7_sweep() and label is None and role in ("dev", "review"):
            return (verify.PLAN_BUILT, verify.PLAN_DONE)
        return super()._session_success_statuses(role, label)

    def _review_converged_statuses(self) -> frozenset[str]:
        if self._v7_sweep():
            return self._bundle_success_statuses("review")
        return super()._review_converged_statuses()

    def _dev_success_status(self) -> str:
        if self._v7_sweep():
            return verify.PLAN_BUILT
        return super()._dev_success_status()

    def _harvest_success_statuses(self) -> frozenset[str]:
        if self._v7_sweep():
            return self._bundle_success_statuses("dev")
        return super()._harvest_success_statuses()

    # ------------------------------------------- v7: bundle plan in a store repo

    @property
    def store_topology(self) -> ticketstore.StoreTopology | None:
        """The ticket store a v7 sweep recorded at its start, located on the live
        project (:func:`~bmad_loop.runs.live_store_topology`); None on v6, and when
        it recorded none (no store to classify, or a sweep older than the record)."""
        recorded = live_store_topology(self.state, self.paths.project)
        return ticketstore.StoreTopology.from_dict(recorded) if recorded else None

    def _land_post_landing_writes(self, task: StoryTask) -> None:
        """Once a bundle's code has landed, publish its accepted plan and its
        ledger close when they live in a ticket store with its own repository
        (T3/T4): the code commit cannot carry a file in another repository. See
        :meth:`_publish_bundle_plan` and :meth:`_publish_bundle_close`."""
        super()._land_post_landing_writes(task)
        self._publish_bundle_plan(task)
        self._publish_bundle_close(task)

    def _publish_bundle_close(self, task: StoryTask) -> None:
        """Commit the ledger close a landed bundle wrote when the ledger lives in a
        store repository (T3/T4), through
        :class:`~bmad_loop.ticketstore.StoreCommitter` as ``chore(sweep): close
        resolved deferred-work entries`` with the ``Bmad-Code-*`` trailers. A
        harvest the isolated terminal carry filed into the same ledger rides this
        commit: the carry leaves it to this publisher rather than committing it
        itself (:meth:`_store_publishes_harvest_carry`, DW-570). Elsewhere the
        close rides the bundle's own code commit (``commit_story``'s
        ``git add -A``, or the merge-back and ``_carry_isolated_ledger_writes``
        under isolation — a T1 worker's unit commit leaves the ledger out, so
        there the carry alone commits it); a store repository's ledger is in no
        tree that commit can reach.

        Keyed on ``task.bundle_closes_intended``, as the isolated carry is: a
        bundle that wrote no close publishes nothing. Withheld while the run holds
        its ledger in doubt (``sweep-ledger-commit-withheld``). Otherwise best
        effort, like :meth:`_publish_bundle_plan`: it runs inside
        ``integrate_unit`` after the merge, so a failed commit journals
        ``store-commit-failed`` (a staged foreign version of the ledger
        ``store-commit-foreign-dirt``) and the close stays uncommitted for a human
        or a later publisher. So does a ledger gone or unreadable in the store
        repository (:meth:`_store_ledger_to_publish`). A ledger already at the
        store's HEAD journals nothing."""
        if self.state.worker_of:
            return  # a worker never lands; its coordinator publishes
        topology = self.store_topology
        if topology is None or topology.store_repo is None or not task.bundle_closes_intended:
            return
        if self._ledger_publish_at_barrier:
            self._owe_ledger_publish()  # published at the cycle's barrier
            return
        ledger = self.workspace.paths.deferred_work
        message = "chore(sweep): close resolved deferred-work entries"
        if not self._store_ledger_to_publish(task, topology.store_repo, ledger, message):
            return
        if self._ledger_unfit_to_publish():
            self._withhold_ledger_publish(message, dw_ids=list(task.bundle_closes_intended))
            return
        self._commit_store_ledger(
            task,
            topology.store_repo,
            ledger,
            message,
            code_commit=self._landed_code_commit(task),
            code_baseline=task.baseline_commit,
        )

    def _defer(self, task: StoryTask, reason: str) -> None:
        """The base defer, then publish the ledger writes it left in a store
        repository (T3/T4, DW-567) through :meth:`_publish_deferred_ledger`. A
        deferred bundle never reaches ``_land_post_landing_writes``, so without
        this its reopened close and harvested deferrals stay dirty in the store.

        On the isolated arm (``self._isolated or task.worktree_path``, the base's
        own test) with the ledger in the shared ticket store, the bundle's close
        was written straight into the one ledger every checkout shares: the
        base's premise that the discarded worktree takes its close with it does
        not hold, so the close is reopened FIRST, ahead of the base's terminal
        save, and the publish never commits a ``done`` for discarded code. A raise
        from that reopen propagates before any defer is recorded, so the task is
        not yet terminal: on a first defer resume takes ``_recover_inflight_bundle``'s
        restart arm (a re-verify that defers again, or a re-drive); on a resumed
        defer — ``defer_reason`` already recorded — it takes the ``resume-defer``
        arm again. Either way a later defer of this bundle undoes the same close,
        its operation id being per run and bundle.
        An unshared ledger copy dies with the worktree, as before. A raise from
        the base (a ``RunPaused`` from its rollback included) propagates
        untouched, with no publish.

        A worker run (`workerrun`) takes the base defer alone: the reopen, the
        harvest carry and the publish are its coordinator's, in dispatch order."""
        if self.state.worker_of:
            super()._defer(task, reason)
            return
        if (self._isolated or task.worktree_path) and self.paths.in_shared_store(
            self.paths.deferred_work
        ):
            self._reopen_ledger_after_defer(task)
        super()._defer(task, reason)
        self._publish_deferred_ledger(task)

    def _publish_deferred_ledger(self, task: StoryTask) -> None:
        """Commit the ledger writes a DEFERRED bundle left when the ledger lives in
        a store repository (T3/T4), through
        :class:`~bmad_loop.ticketstore.StoreCommitter` as ``chore(sweep): record a
        deferred bundle's ledger writes``: the reopen of its close and any
        harvested deferrals, which the isolated defer's harvested carry leaves to
        this publisher rather than committing itself
        (:meth:`_store_publishes_harvest_carry`, DW-570). It also publishes the
        reopen :meth:`_reopen_unlanded_close` makes when an isolated bundle
        escalates or is vetoed (DW-569), under the same message. No code landed,
        so only ``Bmad-Code-Repo`` is stamped. Elsewhere the ledger is in the code
        checkout (or a worktree copy that dies with the unit) and no store commit
        is owed.

        Withheld while the run holds its ledger in doubt
        (``sweep-ledger-commit-withheld`` naming the bundle's ids). Otherwise best
        effort, like :meth:`_publish_bundle_close`: a failed commit journals
        ``store-commit-failed`` (a staged foreign version of the ledger
        ``store-commit-foreign-dirt``) and the writes stay uncommitted for a human
        or a later publisher, as does a ledger gone or unreadable in the store
        repository (:meth:`_store_ledger_to_publish`); a ledger already at the
        store's HEAD journals nothing."""
        if self.state.worker_of:
            return  # the coordinator publishes in its integration lane
        topology = self.store_topology
        if topology is None or topology.store_repo is None:
            return
        if self._ledger_publish_at_barrier:
            self._owe_ledger_publish()  # published at the cycle's barrier
            return
        ledger = self.paths.deferred_work
        message = "chore(sweep): record a deferred bundle's ledger writes"
        if not self._store_ledger_to_publish(task, topology.store_repo, ledger, message):
            return
        if self._ledger_unfit_to_publish():
            self._withhold_ledger_publish(message, dw_ids=list(task.dw_ids))
            return
        self._commit_store_ledger(task, topology.store_repo, ledger, message, code_commit=None)

    def _store_ledger_to_publish(
        self, task: StoryTask, store_repo: Path, ledger: Path, message: str
    ) -> bool:
        """Whether a ledger publisher (:meth:`_publish_bundle_close`,
        :meth:`_publish_deferred_ledger`) commits ``ledger`` in ``store_repo``. A
        ledger outside the store repository answers False with nothing journaled:
        the code commit carries it. A ledger that cannot be located (a
        ``resolve()`` fault), or that is gone, not a regular file or unreadable
        inside the store repository, journals ``store-commit-failed`` naming
        ``message`` and answers False. The write it should hold goes unpublished,
        and that must not read as a publisher with nothing to do."""
        try:
            inside = ledger.resolve().is_relative_to(store_repo.resolve())
        except (OSError, RuntimeError, ValueError) as e:
            fault: str | None = (
                f"the deferred-work ledger {ledger} could not be located "
                f"({type(e).__name__}: {e})"
            )
        else:
            if not inside:
                return False
            text, read_fault = deferredwork.observe_ledger(ledger)
            if read_fault is not None:
                fault = f"the deferred-work ledger {ledger} could not be read ({read_fault})"
            elif text is None:
                fault = f"the deferred-work ledger {ledger} is gone from the store repository"
            else:
                return True
        self.journal.append(
            "store-commit-failed",
            story_key=task.story_key,
            error=f"{fault}; {message!r} was not committed",
        )
        return False

    def _vetoed(self, ctx: HookContext | None, task: StoryTask) -> bool:
        """The base veto routing, after :meth:`_reopen_unlanded_close` when a
        plugin really vetoed (DW-569). Every veto action (``pause``, ``defer``,
        ``skip``) ends the unit without landing its code, so the reopen runs
        ahead of the base's terminal save. Only ``pause`` may degrade a reopen
        fault: ``defer`` and ``skip`` let the run go on to finish, and a finished
        run is out of :func:`~bmad_loop.runs.held_sweep_closes`' reach, so their
        fault propagates before any DEFERRED is recorded, as :meth:`_defer`'s
        does. A stage nobody vetoed is not an end and reaches the base
        untouched."""
        veto = ctx.resolved_veto() if ctx is not None else None
        if veto is not None:
            self._reopen_unlanded_close(task, may_degrade=veto.action == "pause")
        return super()._vetoed(ctx, task)

    def _reopen_unlanded_close(self, task: StoryTask, *, may_degrade: bool = True) -> None:
        """Reopen an isolated bundle's shared-store close when the bundle ends
        without landing (DW-569): before the terminal save of every escalation
        (:meth:`_escalate`, ``WorktreeFlow.escalate_unit`` for an in-flight unit,
        ``WorktreeFlow.keep_branch_and_escalate`` for a failed merge-back), every
        plugin veto (:meth:`_vetoed`) and every re-cut. The defer has its own arm
        (:meth:`_defer`).

        Acts only on the isolated arm (``self._isolated or task.worktree_path``)
        with the ledger in the shared ticket store and a close on record
        (``task.bundle_closes_intended``). There the accepted-dev close went
        straight into the one ledger every checkout shares, and ``open_ids``
        re-bundles only ``open`` entries, so a ``done`` left for code that never
        landed is invisible to every later sweep. Otherwise a no-op that reads
        nothing: in place the rollback owns the ledger, and an unshared ledger
        copy dies with the worktree.

        The reopen is :meth:`_reopen_ledger_after_defer` (the same operation
        id, so only this bundle's close is undone), then
        :meth:`_publish_deferred_ledger` commits it in a store repository.
        ``bundle_closes_intended`` is kept, so a re-armed bundle that lands
        re-closes through :meth:`_carry_isolated_ledger_writes`.

        A ``LedgerReadError`` or ``OSError`` from the reopen journals
        ``sweep-bundle-reopen-failed`` and skips the publish. With
        ``may_degrade`` (every escalation, a ``pause`` veto) that is a visible
        degrade and the end goes on: the pause is the operator stop, turning it
        into a crash would lose its reason, and the paused run stays guarded by
        :func:`~bmad_loop.runs.held_sweep_closes`. Without it (a ``defer`` or
        ``skip`` veto, which do not stop the run) the fault then propagates, so
        the task is not yet terminal and the crashed run stays unfinished and
        guarded. A coordinator's re-cut (`CoordinatorFlowMixin._recut_unit`)
        calls it without too, before it replaces the task: the fault becomes a
        ``story-gate`` pause with the BUILT task and its close kept.

        The other ends of such a run (a pause other than an escalation, a stop,
        a crash) reopen nothing, and no reopen path is built for them (DW-571).
        They are guarded instead, through one read-only discovery,
        :func:`~bmad_loop.runs.held_sweep_closes`: a fresh sweep warns about a
        prior run that still holds closes (``sweep-prior-run-holds-closes``, or
        ``sweep-prior-run-closes-unknown`` when it cannot tell), and ``delete``,
        the TUI delete and ``clean`` refuse to remove that run. ``resolve
        --abandon`` already refuses every sweep run, which is never a replay."""
        if not task.bundle_closes_intended:
            return
        if not (self._isolated or task.worktree_path):
            return
        if not self.paths.in_shared_store(self.paths.deferred_work):
            return
        try:
            self._reopen_ledger_after_defer(task)
        except (deferredwork.LedgerReadError, OSError) as e:
            # `LedgerReadError` is a plain `Exception` (DW-146), so it is named.
            self.journal.append(
                "sweep-bundle-reopen-failed",
                story_key=task.story_key,
                dw_ids=list(task.bundle_closes_intended),
                error=str(e),
            )
            if not may_degrade:
                raise
            return
        self._publish_deferred_ledger(task)

    def _store_publishes_harvest_carry(self, task: StoryTask, *, terminal_composite: bool) -> bool:
        """Whether a sweep store publisher commits the ledger right after this
        harvested carry (DW-570), so the carry's store arm leaves it alone. True
        in two cases:

        - The direct carry the base :meth:`_defer` makes on the isolated arm: it
          runs before the base advances the task to DEFERRED, and this class's
          :meth:`_defer` follows it with :meth:`_publish_deferred_ledger`, the
          documented publisher of the reopened close and the harvest together.
          Committing there would sweep the reopen into a carry commit and leave
          the deferred publisher nothing to do.
        - The terminal composite of a bundle that landed with a close
          (``bundle_closes_intended`` non-empty): ``worktree_flow`` runs the
          carry, then :meth:`_land_post_landing_writes` →
          :meth:`_publish_bundle_close`. Under a shared store the close is
          already in the one ledger, so a carry commit would fold it into
          ``chore(deferred-work): …`` and leave the close publisher nothing.

        A harvest-only terminal composite and the resume replay
        (``_replay_unlatched_ledger_carries``, phase already DEFERRED) have no
        store publisher after them, so the carry commits those itself.

        Also True while :meth:`_settle_deferred_head` runs (its
        :meth:`_publish_deferred_ledger` follows the carry) and for any carry in
        a coordinated cycle, which latches the barrier's commit instead
        (:meth:`_coordinate_with_barrier`)."""
        if self._settling_deferred_head:
            return True
        if self._ledger_publish_at_barrier:
            self._owe_ledger_publish()
            return True
        if terminal_composite:
            return bool(task.bundle_closes_intended)
        return task.phase != Phase.DEFERRED

    def _publish_bundle_plan(self, task: StoryTask) -> None:
        """Commit ``task``'s accepted bundle plan in the store's repository through
        :class:`~bmad_loop.ticketstore.StoreCommitter`, as ``chore(sweep): <bundle>
        plan [bmad-loop <run>]`` with the ``Bmad-Code-*`` trailers. The ledger is
        not part of it: :meth:`_publish_bundle_close` commits the bundle's ledger
        close on its own. An unversioned store (T2/T6) journals
        ``store-unversioned`` once per run.

        Best effort, like a tickets run's retro commit, and never a pause: the plan
        on disk is the record, and the code has already landed. A failed commit
        journals ``store-commit-failed``, a staged foreign version of the plan
        ``store-commit-foreign-dirt``; the plan then stays uncommitted in the store
        for a human (no latch replays it)."""
        topology = self.store_topology
        if topology is None or topology.per_worktree() or not task.spec_file:
            return
        if topology.store_repo is None:
            self._note_store_unversioned(topology)
            return
        plan = verify.resolve_spec_path(task.spec_file, self.paths)
        try:
            inside = plan.resolve().is_relative_to(topology.store_repo.resolve())
        except (OSError, RuntimeError, ValueError):
            inside = False
        if not inside or not plan.is_file():
            return  # not a store-repo plan: the code commit carried it, or nothing
        committer = ticketstore.StoreCommitter(topology.store_repo, self.paths.repo_root)
        try:
            result = committer.commit(
                task.story_key,
                [plan],
                f"chore(sweep): {task.story_key} plan [bmad-loop {self.state.run_id}]",
                code_commit=self._landed_code_commit(task),
                code_baseline=task.baseline_commit,
            )
        except ticketstore.StoreCommitError as e:
            self.journal.append("store-commit-failed", story_key=task.story_key, error=str(e))
            return
        if result.foreign:
            self.journal.append(
                "store-commit-foreign-dirt", story_key=task.story_key, count=len(result.foreign)
            )
            return
        self.journal.append("store-committed", story_key=task.story_key, commit=result.sha)

    def _note_store_unversioned(self, topology: ticketstore.StoreTopology) -> None:
        """Journal ``store-unversioned`` once per run: a bundle plan in an
        unversioned store lives on disk only, with no history to recover it from."""
        if self._unversioned_noted is None:
            self._unversioned_noted = any(
                e.get("kind") == "store-unversioned" for e in self.journal.entries()
            )
        if not self._unversioned_noted:
            self.journal.append("store-unversioned", layout=topology.layout)
            self._unversioned_noted = True

    def _bundle_artifact_home_wording(self) -> tuple[str, str]:
        """How the bundle prompt names the artifact home: the phrase after "in"
        and the phrase after "relative to". v6 names the configured
        ``implementation_artifacts`` key; v7 has no such key and names the
        initiative folder (or ``output_folder``) by its project-relative path."""
        if not self._v7_sweep():
            return (
                "the configured `implementation_artifacts` directory",
                "`implementation_artifacts`",
            )
        paths = self.workspace.paths
        home = paths.implementation_artifacts
        try:
            shown = home.relative_to(paths.project).as_posix()
        except ValueError:
            shown = home.as_posix()
        if paths.initiative_folder is None:
            return f"the `output_folder` directory `{shown}`", "the `output_folder` directory"
        return f"the initiative folder `{shown}`", "the initiative folder"

    def _worker_plan_slug(self, task: StoryTask) -> str | None:
        """The exact plan slug a parallel worker's bundle session is told to use,
        ``<bundle key>-bundle``, or None outside one. Only a v7 sweep worker run
        whose plans land in the shared ticket store gets one: its sibling workers
        write their plans into the same initiative folder, so a scan for the
        newest plan (the unpinned first-attempt read-back) could take a sibling's
        plan for this bundle's. The read-back accepts only this slug's names
        (`_result_name_pattern_for`). The ``-bundle`` terminator is what keeps
        the bind exact: bundle keys may extend one another (``dw-foo`` and the
        deduped ``dw-foo-2``), and build-auto's own collision suffix is a
        trailing ``-<n>``, so a name ending in a bare key could be either. In a
        T1 layout every worktree has its own initiative folder, and a sequential
        sweep has no sibling writer, so both keep the plain slug hint."""
        if not (
            self._v7_sweep()
            and self.state.worker_of
            and self.paths.in_shared_store(self.paths.implementation_artifacts)
        ):
            return None
        return f"{task.story_key}-bundle"

    def _result_name_pattern_for(
        self, task: StoryTask, prompt: str, label: str | None
    ) -> str | None:
        """Bind a parallel worker's unpinned bundle read-back to the plan slug its
        prompt named (`_worker_plan_slug`): ``plan-<slug>.md``, build-auto's
        ``-<n>`` collision suffixes of it, and its no-plan fallback result under
        the same slug. Only when the prompt carries the slug, as `expected_spec`
        pins only a spec the prompt names; a labeled workflow session owes a
        different marker and is never bound."""
        slug = self._worker_plan_slug(task)
        if label is not None or slug is None or f"`{slug}`" not in prompt:
            return super()._result_name_pattern_for(task, prompt, label)
        prefixes = "|".join(re.escape(p) for p in ("plan-", *devcontract.FALLBACK_RESULT_PREFIXES))
        return rf"(?:{prefixes}){re.escape(slug)}(?:-[0-9]+)?\.md"

    def _generic_bundle_prompt(self, task: StoryTask, feedback: Path | None) -> str:
        """Bundle invocation for the generic dev primitive (disk-resolved, see
        ``Engine._dev_skill``): the self-contained
        intent.md (intent + verbatim ledger entries) is handed over as freeform
        intent. The orchestrator owns the deferred-work ledger — the skill is told
        not to edit it — and records resolution itself in `_post_dev_accepted_sync`.
        On a repair the bundle spec is re-opened first (B6) so step-01 resumes.

        A patch-restore re-drive (#2564, #75) must point at the bundle spec
        explicitly: only step-01's spec-pointer intent check EARLY EXITs on the
        `in-review` status the re-arm set — before step-01's version-control
        sanity check, which would otherwise HALT `blocked` on the diff
        `_restore_patch` just laid onto the tree. The freeform intent.md pointer
        takes the path where that dirty-tree check runs first."""
        bundle_ref = task.bundle_file or task.story_key
        home_in, home_rel = self._bundle_artifact_home_wording()
        artifact_only_guidance = (
            "\n\nArtifact-only receipt: only if this session's actual deliverables are "
            f"confined to ignored content in {home_in} "
            "strictly inside the code repository, you may write "
            "`Artifact only: true` on its own line beside `Status:` in this session's "
            "last genuine `## Auto Run Result` section. Author that marker in the "
            "current session, outside fenced blocks and without an orchestrator "
            "repair note; frontmatter does not assert the receipt. The value must "
            "be the strict boolean `true`. Do not assert it for ordinary changes "
            "or other nonqualifying deliverables, or based on old artifacts alone. "
            "The ordinary proof-of-work probe must first positively find no changes; "
            "the receipt gate then requires a positive ignored-file listing scoped "
            "to that directory. The listing cannot prove which files you wrote. "
            "All other verification and ledger-close checks still apply. In an "
            "isolated worktree, successful integration publishes the accepted ignored "
            "bundle spec before teardown. To publish additional ignored regular files, "
            f"list their exact paths relative to {home_rel} in the "
            "accepted spec's `artifact_deliverables` frontmatter list. Directories, "
            "globs, absolute paths, traversal, symlinks, and the orchestrator-owned "
            "ledger and sprint board are forbidden. Undeclared files are not copied. "
            "Publication checks destination baselines captured before execution; "
            "conflicting main-checkout changes pause publication and retain source "
            "artifacts for recovery. Accepting the receipt alone does not publish files."
        )
        # The environment-claim clause (DW-523) closes each leg's invocation
        # sentence, ahead of the artifact-only paragraph — "" without probes, so
        # the default prompt is unchanged. This engine has no park clause.
        env_claim = self._environment_claim_instruction()
        env_sentence = f" {env_claim}" if env_claim else ""
        # On v7 build-auto names the plan it writes for a free-form intent
        # (`plan-<slug>.md` in the initiative folder) and leads the slug with a
        # tracking identifier when told to. For a sequential sweep the hint only
        # makes the plan easy for an operator to find: the read-back still
        # discovers it by scan. A parallel worker on a shared store is told the
        # exact slug instead, and its read-back accepts only that name
        # (`_worker_plan_slug`).
        worker_slug = self._worker_plan_slug(task)
        if worker_slug is not None:
            slug_hint = (
                f" Use exactly `{worker_slug}` as the plan slug: other bundles are "
                f"being built in the same folder at the same time, and only a plan "
                f"named for this slug is read back as this bundle's."
            )
        elif self._v7_sweep():
            slug_hint = f" Lead the plan slug with `{task.story_key}`."
        else:
            slug_hint = ""
        if feedback is None:
            if task.restore_patch and task.spec_file:
                return (
                    f"/{self._dev_skill()} Resume review of the in-review spec at "
                    f"`{task.spec_file}` for the deferred-work bundle `{bundle_ref}`. "
                    f"The attempted change was restored onto the working tree after "
                    f"an intent-gap resolution; review it against the amended spec. "
                    f"Do NOT edit the deferred-work ledger; the orchestrator records "
                    f"resolution.{env_sentence}{artifact_only_guidance}"
                )
            # A retry after a rolled-back attempt names its verified parked work
            # (#777); a superseded bundle's ref is suppressed by the shared builder.
            preserved = self._retry_preserve_notice(task)
            return (
                f"/{self._dev_skill()} Implement the deferred-work bundle described in "
                f"`{bundle_ref}` — it carries the intent and the verbatim ledger "
                f"entries to resolve. Do NOT edit the deferred-work ledger; the "
                f"orchestrator records resolution.{slug_hint}{env_sentence}"
                f"{artifact_only_guidance}"
            ) + (f"\n\n{preserved}" if preserved else "")
        self._reset_spec_for_repair(task)
        spec_ref = task.spec_file or bundle_ref
        return (
            f"/{self._dev_skill()} Resume the autonomous dev session on the in-progress "
            f"spec at `{spec_ref}` for the deferred-work bundle `{bundle_ref}`. The "
            f"previous session's work failed deterministic verification; repair the "
            f"working tree so verification passes without changing the frozen intent "
            f"contract or editing the deferred-work ledger. Verification evidence is "
            f"in `{feedback}`.{env_sentence}{artifact_only_guidance}"
        )

    def _post_dev_state_sync(self, task: StoryTask, result_json: dict | None) -> None:
        """No-op: bundles have no sprint-status row for the pre-gate sync.

        This override and the accepted-only override below are one behavior
        change. Leaving the former close here as well would run bundle closure
        twice at two different gate positions.
        """
        return

    def _post_dev_accepted_sync(self, task: StoryTask, result_json: dict | None) -> None:
        """Generic-path ledger single-writer for bundles. The decoupled
        bmad-build-auto skill does not touch the ledger, so the orchestrator marks
        each dw id the bundle owns ``done`` once the bundle's spec reaches the
        terminal status for the current stage. No-op on the legacy path.

        This runs only after the artifact gate, verify commands, and ``decide_dev``
        have accepted the attempt. In particular, ``outcome.ok`` is insufficient:
        a CRITICAL escalation in the session result preempts that outcome. The
        review gate later requires these entries closed; ``_verify_review`` retains
        its separate reclose because a review session can rewrite the ledger.
        """
        if not self._generic_dev():
            return
        spec_file = result_mapping(result_json).get("spec_file")
        if not spec_file:
            return
        success_statuses = self._bundle_success_statuses("dev")
        self._close_bundle_ledger_when_spec_status(
            task, str(spec_file), success_statuses, site="bundle-close-locked"
        )

    def _bundle_success_statuses(self, stage: Literal["dev", "review"]) -> frozenset[str]:
        """The spec statuses at which a bundle's ``stage`` has finished its spec:
        the dev close and the review reclose read them, and so do
        ``verify_dev_bundle`` and ``verify_review_bundle``.

        v6: dev hands off at ``in-review`` when the legacy dev skill does,
        otherwise both stages end at ``done``. v7: build-auto finishes a plan at
        ``built``, and a follow-up review of a ``built`` plan leaves it ``built``;
        ``done`` is accepted too, for a plan a human already accepted. A bundle is
        not a ticket, so nothing marks its plan ``done``: it stays ``built``."""
        if self._v7_sweep():
            return frozenset({verify.PLAN_BUILT, verify.PLAN_DONE})
        if stage == "dev" and self._dev_review_enabled():
            return frozenset({"in-review"})
        return frozenset({"done"})

    def _bundle_close_operation_id(self, task: StoryTask) -> str:
        """Stable identity for a close and its possible defer-time undo. The
        format is :func:`~bmad_loop.runs.bundle_close_operation_id`, which the
        held-close discovery (:func:`~bmad_loop.runs.held_sweep_closes`) shares.

        Keyed on the coordinator's run id in a worker run, so the coordinator's
        reopen of a deferred bundle finds the close its worker wrote."""
        return bundle_close_operation_id(self.state.worker_of or self.state.run_id, task.story_key)

    def _bundle_close_note(self, task: StoryTask) -> str:
        """Resolution note shared by a bundle close and its possible undo. The
        format is :func:`~bmad_loop.runs.bundle_close_note`, which the held-close
        discovery shares."""
        return bundle_close_note(task.story_key)

    def _close_declared_deferred(
        self, task: StoryTask, snapshot: list[_ArmedClose] | None = None
    ) -> None:
        """No-op: a bundle's ledger closure is owned by
        ``_close_bundle_ledger_when_spec_status``, which runs after accepted dev
        because ``verify_review_bundle`` *requires* those entries closed before the
        later commit boundary. Letting the base class's commit-boundary hook (#234)
        also fire here would re-derive closure for a task whose ids come from
        ``task.dw_ids``, not from a ``closes_deferred:`` declaration."""

    def _close_bundle_ledger_when_spec_status(
        self,
        task: StoryTask,
        spec_file: str,
        success_statuses: frozenset[str],
        kind: str = "sweep-bundle-closed",
        *,
        site: str,
    ) -> None:
        """Mark the bundle's ids ``done`` once its spec reaches one of
        ``success_statuses`` (:meth:`_bundle_success_statuses` for the stage).

        Called once after accepted dev (``_post_dev_accepted_sync``,
        ``site="bundle-close-locked"``) and again by the review-leg reclose
        (``_verify_review``, ``site="bundle-reclose-locked"``). The catch sits here
        rather than at those callers so there is one arm and one row shape; the
        ``site`` kwarg is what tells the two apart in the journal — keyword-only
        with no default, so a further caller must name its own token rather than
        inherit the accepted-dev one.

        The mutator's own locked re-read (DW-280): ``mark_done_many_reopenable``
        takes ``read_for_write`` under the ledger lock ahead of every write, so a
        ledger that turns undecodable or suffers an OS read fault (DW-279) raises
        ``LedgerReadError`` from the call itself with nothing flipped. Bare, that crashed the run at
        the accepted-dev close with the session's work on disk. It now routes to
        ``_pause_for_bundle_close_repair`` — the sweep's own route, not the
        engine's ``ledger-read-refused`` — with ``bundle_closes_intended`` already
        assigned, so the resume arms re-drive the close. ``LedgerReadError`` ALONE:
        an ``OSError`` here is a write fault as often as a read one and stays on
        the DW-182/186 contract.
        """
        spec_path = verify.resolve_spec_path(spec_file, self.workspace.paths)
        if not spec_path.is_file():
            return
        fm = self._observed_frontmatter(spec_path, task.story_key, "bundle-ledger-close")
        if fm is None:
            return
        if verify.status_of(fm) not in success_statuses:
            return
        ledger = self.workspace.paths.deferred_work
        note = self._bundle_close_note(task)
        # Record the intended ids, never only `marked`. This method is called once
        # after accepted dev and again by the review-leg reclose. The second call
        # normally finds every entry already done, so `marked` is empty; deriving
        # the record from it would erase exactly the state a landing bundle needs.
        task.bundle_closes_intended = list(task.dw_ids)
        try:
            marked = deferredwork.mark_done_many_reopenable(
                ledger,
                task.dw_ids,
                self._today(),
                note,
                self._bundle_close_operation_id(task),
            )
        except deferredwork.LedgerReadError as e:
            # A plain `Exception` on purpose (DW-146), so it must be named: no
            # `except OSError` would ever see it. The record above stays as
            # assigned — it is what the resume's re-drive closes.
            self._pause_for_bundle_close_repair(
                task, ledger, e, site=site, dw_ids=list(task.dw_ids)
            )
        if marked:
            self.journal.append(kind, story_key=task.story_key, dw_ids=marked)

    def _reopen_ledger_after_defer(self, task: StoryTask) -> None:
        """Reopen only this run's bundle closes after its code was discarded.

        ``Engine._defer`` deliberately restores the whole post-review ledger after
        rollback so harvested findings survive. That restore can also replay a
        bundle close whose code no longer exists. :meth:`_defer` also calls this on
        the isolated arm when the ledger is in the shared ticket store, where the
        mount wrote its close straight into the one ledger every checkout shares
        (DW-567), and :meth:`_reopen_unlanded_close` calls it on the same arm when
        the bundle escalates or is vetoed (DW-569). The operation-specific undo marker
        makes this "undo my close", not "open these ids": human, legacy, and earlier
        run closures remain untouched. Replaying this method is idempotent.
        """
        ledger = self.workspace.paths.deferred_work
        note = self._bundle_close_note(task)
        operation_id = self._bundle_close_operation_id(task)
        # ONE locked read->edit->write (#286/#469): the per-id `mark_open`
        # comprehension this replaces took the lock once per id, and a rollback
        # that leaves some closes undone and others standing is the one shape this
        # method exists to prevent. Order and skip semantics are `mark_open_many`'s
        # own, which are the comprehension's.
        reopened = deferredwork.mark_open_many(ledger, list(task.dw_ids), note, operation_id)
        if reopened:
            self.journal.append("sweep-bundle-reopened", story_key=task.story_key, dw_ids=reopened)

    def _carry_isolated_ledger_writes(self, task: StoryTask) -> None:
        """The base hook's sweep half: re-apply this bundle's ledger CLOSES to the
        MAIN checkout after an isolated unit lands, the base having first carried
        the harvest.

        ``super()`` runs FIRST, and that is a contract rather than a style choice.
        ``deferredwork.append_entry``'s idempotence scan is OPEN-ONLY, so a close
        applied ahead of the harvest hides an already-filed row from it and mints a
        duplicate under a fresh id. The base hook now ends with a CLOSE of its own
        (``_carry_story_deferred_closes``, #458) and still satisfies the rule, since
        both of its appends precede it; the two closes never coexist on one task,
        because ``_close_declared_deferred`` is a no-op here and a story run has no
        bundle. ``_carry_harvested_deferrals`` defends the same
        hazard a second time with its own status-agnostic pre-scan, which is exactly
        why the order is pinned by a test: with that second line of defence in place
        a reversal is silent today and would only surface if the pre-scan were ever
        narrowed back to the writer's semantics.

        ``_close_bundle_ledger_when_spec_status`` writes
        ``self.workspace.paths.deferred_work`` — under ``scm.isolation = "worktree"``
        that is the unit worktree's copy. The shape this rescues is a GITIGNORED
        ledger named in ``scm.worktree_seed``: the flip lands in the worktree, then
        ``finalize_commit``'s ``git add -A`` skips the ignored path in silence, so it
        never rides the unit branch and the merge brings nothing over. The bundle's
        entries stay ``open``, ``deferredwork.open_ids`` re-bundles them, and every
        later sweep re-triages work that is already done — an unbounded loop rather
        than a one-time drop, which is what makes this worth a carry.

        A TRACKED ledger takes the same route in a coordinated T1 sweep: a worker's
        unit commit leaves it out (:meth:`_unit_commit_excluded_paths`), so two
        in-flight bundles never merge competing whole-file copies, and this carry,
        run by the coordinator after each merge in lane order, is what files the
        bundle's harvest and close on the target, each in its own commit.

        An UNSEEDED gitignored ledger is a different, still-open hole this cannot
        reach: a worktree checks out tracked files only, so the ledger is absent
        there entirely, ``verify_review_bundle`` (which reads the WORKTREE's copy)
        never sees the ids ``done``, and the unit DEFERS on a fixable retry instead
        of landing. That shape is loud where this one is silent, and no DONE-leg
        carry helps a unit that never reaches DONE (#426).

        DONE leg only, deliberately: ``Engine._defer``'s isolated arm calls
        ``_carry_harvested_deferrals`` directly and never this hook, and
        ``_replay_unlatched_ledger_carries``'s DEFERRED leg matches it for the same
        reason. A defer discarded the code the close claims to have RESOLVED, and a
        close is the most expensive engine-side write to leave behind — ``open_ids``
        re-bundles only ``open`` entries, so a wrong ``done`` is invisible to every
        future sweep.

        Keyed on ``task.bundle_closes_intended``, never on the ids the in-worktree
        close managed to flip: those are exactly empty in the broken case above.
        The close is written reopenable, with the same note and operation id as the
        in-worktree close, so a carried row is indistinguishable from one that
        arrived through the merge instead of a second row shape for one event.

        No ``_generic_dev()`` guard, unlike the two ledger WRITERS: the record is
        the guard. ``bundle_closes_intended`` is assigned only by
        ``_close_bundle_ledger_when_spec_status``, which ``_post_dev_accepted_sync``
        reaches on the generic path alone, so on the legacy path — where the session
        owns the ledger — it is empty and this returns before touching anything. A
        second predicate saying the same thing would be a branch no test can redden.

        The commit is best effort, where ``_carry_harvested_deferrals`` re-raises on
        a ledger git can own. The asymmetry is deliberate: that method's raise is
        backed by ``harvest_carry_commit_pending``, so a replay still owes the commit
        after dedup empties its carried list. This carry has no such latch and its
        flips are idempotent, so for a ledger whose close also rides the merge (a
        seeded gitignored ledger git cannot commit, or a tracked one the unit
        commit carried) a replay finds nothing left to commit — raising here would
        cost the run its ``integrate_unit`` over bookkeeping whose real work is
        already done. The flips themselves are unguarded: losing them is the hazard
        this exists to prevent.

        A T1 worker bundle is the exception, because this carry is the ONLY
        committer of its close: a crash between the flips and the commit leaves an
        uncommitted ``done`` the replay's idempotent flips cannot see (``carried``
        is empty), and that dirty ledger then refuses every later landing that
        carries a ledger payload. So when the flips are a no-op on a landed worker
        bundle's tracked ledger that still differs from HEAD, the replay commits it
        (:meth:`_commit_replayed_bundle_close`) — but only content it can prove is
        its own close: HEAD's blob plus this bundle's reopenable close, under the
        date the carry persisted before its first write
        (``bundle_close_carry_date``). Anything more is journaled
        ``sweep-bundle-close-carry-uncommitted`` and left for the operator. For
        the same reason a ``GitError`` from that bundle's close commit RAISES
        rather than degrading when git can own the ledger
        (:meth:`_commit_bundle_close_carry`), so the latch stays False and the
        resume retries the close's commit alone.

        One fault here RAISES, as a pause rather than a crash — the mutator's own
        locked read (DW-280). ``mark_done_many_reopenable`` takes ``read_for_write``
        under the ledger lock ahead of every write, so a MAIN ledger that is
        undecodable when this half runs raises ``LedgerReadError`` from the call
        itself, before the flips the carry exists to make. That is the one fault
        the best-effort argument does not cover: nothing is on disk yet, so
        degrading would lose exactly the closes this hook is for. Bare, it crashed
        the run after the merge with ``isolated_ledger_carried`` False (neither
        ``worktree_flow.integrate_unit`` nor ``_replay_unlatched_ledger_carries``
        catches it). It now routes to ``_pause_for_bundle_close_repair`` under
        ``bundle-close-carry-locked``, the latch left False by the call site — so
        ``bmad-loop resume`` replays the whole hook through
        ``_replay_unlatched_ledger_carries`` once the ledger reads. Since DW-286
        the base half's harvest carry routes both its pre-read and locked append
        through the same sweep-owned story-gate repair route. The direct
        pre-terminal carry from ``Engine._defer`` retains the engine escalation
        route.

        A publication REFUSAL (DW-237) is best effort on strictly stronger terms.
        ``verify.unpublishable_target`` answers a different question from a
        ``GitError`` — not "can git own this path" but "is this operand a publishable
        file at all". For the three DURABLE causes — ``target-absent``,
        ``target-not-a-file`` and ``target-undecodable`` (bytes nobody can decode,
        split from the OS fault by the guard itself; DW-237) — that
        is answered off an on-disk shape a replay re-reads and refuses identically,
        so there is nothing for a raise to buy even in principle.
        ``target-unreadable`` is the one TRANSIENT cause, a probe fault the next pass
        may not see, so that argument does not cover it — but nothing here needs it
        to: this carry holds no commit latch, its flips are idempotent, and its
        commit was already best effort, so a refusal costs it exactly what a
        ``GitError`` already did. The one exception is a T1 worker bundle's close,
        whose sole committer this carry is: there ``_commit_bundle_close_carry``
        hands a ``target-unreadable`` ledger to its commit, whose ``GitError``
        raises and leaves the latch False. It is ``Engine._carry_harvested_deferrals``, the
        one publisher with a durable latch, that keeps ``target-unreadable`` on its
        retry path instead of refusing it — and refuses the durable three, the
        undecodable one included, because git accepts any bytes and a fall-through
        there commits the corrupt ledger. The row is journalled beside the
        ``-uncommitted`` one rather than folded into it: the two name different
        operator repairs.
        """
        super()._carry_isolated_ledger_writes(task)
        if not task.bundle_closes_intended:
            return
        ledger = self.paths.deferred_work
        if not task.bundle_close_carry_date:
            # Durable before the first write: a replay on a later day re-applies
            # and proves the close under the date this carry wrote, not today's.
            task.bundle_close_carry_date = self._today()
            self._save()
        try:
            carried = deferredwork.mark_done_many_reopenable(
                ledger,
                task.bundle_closes_intended,
                task.bundle_close_carry_date,
                self._bundle_close_note(task),
                self._bundle_close_operation_id(task),
            )
        except deferredwork.LedgerReadError as e:
            # A plain `Exception` on purpose (DW-146), so it must be named: no
            # `except OSError` would ever see it. `LedgerReadError` includes the
            # OS-read subclass `LedgerReadFault` (DW-279); pre-lock probes and
            # lock/write failures retain raw `OSError` and their existing route.
            self._pause_for_bundle_close_repair(
                task,
                ledger,
                e,
                site="bundle-close-carry-locked",
                dw_ids=list(task.bundle_closes_intended),
            )
        if carried:
            self._commit_bundle_close_carry(task, ledger, carried)
        else:
            self._commit_replayed_bundle_close(task, ledger)
        self.journal.append("sweep-bundle-close-carried", story_key=task.story_key, dw_ids=carried)

    def _bundle_close_carry_sole_committer(self, task: StoryTask) -> bool:
        """Whether the close carry is the only committer of ``task``'s close: a
        bundle landed from a worker run (``task.story_key in self.state.workers``)
        whose code repository tracks the ledger (:meth:`_ledger_in_checkout`), so
        the worker's unit commit left the ledger out
        (:meth:`_unit_commit_excluded_paths`)."""
        return task.story_key in self.state.workers and self._ledger_in_checkout()

    def _bundle_close_carry_owned(self, task: StoryTask, ledger: Path) -> bool:
        """Whether a failed close commit must stay retryable: this carry is the
        close's only committer (:meth:`_bundle_close_carry_sole_committer`) and
        git can own the ledger (``_harvest_carry_commit_may_degrade`` False)."""
        return self._bundle_close_carry_sole_committer(
            task
        ) and not self._harvest_carry_commit_may_degrade(ledger)

    def _require_ledger_in_head(self, ledger: Path) -> None:
        """Raise ``GitError`` unless HEAD holds the main ledger's on-disk content.

        Asked only after ``commit_paths`` reported nothing to commit for an owned
        close: a close already in HEAD is that answer's honest case, while a
        ledger git will not stage — an ``assume-unchanged`` or ``skip-worktree``
        flag on its index entry hides the flipped ``done`` from ``git add`` — is
        not, and committing nothing there would latch a close HEAD never got."""
        repo = self.paths.repo_root
        try:
            rel = ledger.resolve().relative_to(repo.resolve()).as_posix()
        except (OSError, RuntimeError, ValueError) as e:
            raise verify.GitError(f"cannot resolve the main ledger {ledger}: {e}") from e
        head = verify.file_bytes_at_revision(repo, "HEAD", rel)
        try:
            in_head = head is not None and verify.file_holds_content(repo, rel, ledger, head)
        except OSError as e:
            raise verify.GitError(f"cannot read the main ledger {ledger}: {e}") from e
        if not in_head:
            raise verify.GitError(
                f"git committed nothing for the main ledger {rel}, yet HEAD does not"
                f" hold it; check `git ls-files -v -- {rel}` for an assume-unchanged"
                " (h) or skip-worktree (S) flag and clear it"
            )

    def _commit_bundle_close_carry(self, task: StoryTask, ledger: Path, dw_ids: list[str]) -> None:
        """Commit the main ledger as ``task``'s bundle close carry, best effort
        (:meth:`_carry_isolated_ledger_writes`' docstring has the argument).

        Except where this carry owns the close (:meth:`_bundle_close_carry_owned`:
        its only committer, on a ledger git can own): there a ``GitError`` is
        journaled ``sweep-bundle-close-carry-uncommitted`` and RAISED, so the
        caller never latches ``isolated_ledger_carried`` and the resume's
        ``_replay_unlatched_ledger_carries`` runs the carry again, whose
        idempotent flips hand the commit to :meth:`_commit_replayed_bundle_close`
        — the close alone, not the code. Swallowed there, the uncommitted
        ``done`` would stay on the main ledger with no pass left to commit it.
        Two shapes join that raise there: a transient ``target-unreadable``
        refusal goes to ``commit_paths`` instead of refusing (its ``GitError``
        then raises, and a recovered ledger simply commits), and a commit that
        reports nothing to commit raises unless HEAD already holds the ledger
        (:meth:`_require_ledger_in_head`)."""
        # The DW-237 publishable-target guard, before any git runs: `commit_paths`
        # forces every operand LITERAL, so a ledger replaced by a DIRECTORY is
        # handed to `git add` as a pathspec and staged RECURSIVELY under this
        # `chore(deferred-work):` message. Refused, never raised, on the three
        # durable causes — see the carry's best-effort argument. The transient
        # `target-unreadable` refuses too, except where this carry is the close's
        # sole committer: refused there, the caller would latch a close nothing
        # commits, so it is handed to `commit_paths` as
        # `Engine._carry_harvested_deferrals` hands its own, and the owned-close
        # raise below keeps the latch False for the resume.
        refusal = _publication_refusal(ledger, "ledger")
        if (
            refusal is not None
            and refusal[0] == "target-unreadable"
            and self._bundle_close_carry_sole_committer(task)
        ):
            refusal = None
        if refusal is not None:
            cause, error = refusal
            extra = {} if error is None else {"error": error}
            self.journal.append(
                "sweep-bundle-close-carry-refused",
                story_key=task.story_key,
                dw_ids=dw_ids,
                refuse_cause=cause,
                **extra,
            )
            return
        try:
            sha = verify.commit_paths(
                self.paths.repo_root,
                f"chore(deferred-work): close {task.story_key}'s bundle ids",
                [ledger],
            )
            if sha is None and self._bundle_close_carry_owned(task, ledger):
                self._require_ledger_in_head(ledger)
        except verify.GitError as e:
            self.journal.append(
                "sweep-bundle-close-carry-uncommitted",
                story_key=task.story_key,
                dw_ids=dw_ids,
                error=str(e),
            )
            if self._bundle_close_carry_owned(task, ledger):
                raise

    def _commit_replayed_bundle_close(self, task: StoryTask, ledger: Path) -> None:
        """Commit a landed T1 worker bundle's close an earlier carry flipped but
        never committed, when this pass's flips found nothing to do.

        The owned case only: ``task`` landed from a worker run
        (``task.story_key in self.state.workers``), the code repository tracks the
        ledger (:meth:`_ledger_in_checkout`) and HEAD carries it. There this
        carry is the sole committer of the bundle's close — the worker's unit
        commit left the ledger out (:meth:`_unit_commit_excluded_paths`) — so a
        crash between the flips and their commit would otherwise leave an
        uncommitted ``done`` on the main ledger for good, and that dirty ledger
        refuses every later landing whose task carries a ledger payload
        (``WorktreeFlow._carried_artifact_rels``). Every other case — a
        sequential bundle, a shared-store or untracked ledger, a ledger outside
        the repo, or one that already matches HEAD — returns untouched.

        The commit runs only when both places git holds the ledger prove to be
        this bundle's close and nothing else (``_harvest_carry_holds_only_this_carry``
        is the model): the working tree holds
        ``deferredwork.apply_reopenable_close`` of HEAD's blob under this close's
        ids, date, note and operation id, and the index holds no content the
        commit would lose (HEAD's blob or that same text). The date is the one
        the carry persisted before its first write (``bundle_close_carry_date``),
        so a replay on a later day still proves the close that carry wrote; a
        task saved before that record existed falls back to today. A ledger
        proven to hold more — an operator's edit beside the close, or a HEAD blob
        that does not decode — is journaled ``sweep-bundle-close-carry-uncommitted``
        with the reason in ``error`` and left for the operator: the next landing
        then refuses loudly on the dirty ledger instead of a commit sweeping a
        foreign edit under this bundle's subject. A git or OS fault while reading
        that proof, or while resolving the ledger's path, is journaled the same
        way and RAISED, so the caller leaves ``isolated_ledger_carried`` False and
        the resume proves the close again once the read succeeds."""
        if not self._bundle_close_carry_sole_committer(task):
            return
        repo = self.paths.repo_root
        ids = list(task.bundle_closes_intended)
        try:
            resolved_ledger, resolved_repo = ledger.resolve(), repo.resolve()
        except ValueError:
            return  # an embedded NUL: durable, and no commit could own it
        except (OSError, RuntimeError) as e:
            # The flips just read this ledger, so a resolve fault is no proof it
            # sits outside the repo: RAISE like the proof-read arm below, so the
            # latch stays False and the resume proves the close again.
            self.journal.append(
                "sweep-bundle-close-carry-uncommitted",
                story_key=task.story_key,
                dw_ids=ids,
                error=f"could not resolve the main ledger {ledger}: {e}",
            )
            raise verify.GitError(f"cannot resolve the main ledger {ledger}: {e}") from e
        try:
            rel = resolved_ledger.relative_to(resolved_repo).as_posix()
        except ValueError:
            return  # outside the repo: no commit could own it
        try:
            head = verify.file_bytes_at_revision(repo, "HEAD", rel)
            if head is None or verify.file_holds_content(repo, rel, ledger, head):
                return  # untracked (not T1's carry to commit), or nothing owed
            head_text = head.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            expected = deferredwork.apply_reopenable_close(
                head_text,
                ids,
                task.bundle_close_carry_date or self._today(),
                self._bundle_close_note(task),
                self._bundle_close_operation_id(task),
            )
            intended = expected.replace("\n", os.linesep).encode("utf-8")
            proven = (
                expected != head_text
                and verify.file_holds_content(repo, rel, ledger, intended)
                and verify.index_holds_no_foreign_content(repo, rel, intended)
            )
            error = (
                None
                if proven
                else "the main ledger holds more than this bundle's close over HEAD;"
                " left uncommitted for the operator"
            )
        except (verify.GitError, OSError) as e:
            # A git or OS read fault proves nothing either way, and journaling it
            # as a refusal would let the caller latch a close nothing committed:
            # RAISE, so the latch stays False and the resume proves it again.
            self.journal.append(
                "sweep-bundle-close-carry-uncommitted",
                story_key=task.story_key,
                dw_ids=ids,
                error=f"could not read the state that proves this bundle's close: {e}",
            )
            raise
        except ValueError as e:
            # `UnicodeDecodeError` is a `ValueError`: HEAD's blob does not decode,
            # a durable shape a replay re-reads identically.
            error = f"could not prove the main ledger holds only this bundle's close: {e}"
        if error is not None:
            self.journal.append(
                "sweep-bundle-close-carry-uncommitted",
                story_key=task.story_key,
                dw_ids=ids,
                error=error,
            )
            return
        self._commit_bundle_close_carry(task, ledger, ids)

    def _artifact_baseline(self, task: StoryTask) -> dict[str, list[int] | None] | None:
        """Fingerprint the ignored entries under `implementation_artifacts` at the
        attempt's start, so `verify_dev_bundle`'s artifact-only receipt (DW-273)
        credits only what THIS attempt creates or changes. Stamped from
        `self.workspace` — the unit under isolation — like the baseline pair the
        receipt is measured beside. Observation may degrade: a git fault journals
        `bundle-artifact-baseline-unavailable` and stamps `None`, on which the
        receipt refuses (the attempt is still driven; only the relaxation is
        withheld), rather than ending the run over a probe a bundle with a real
        change never needs."""
        paths = self.workspace.paths
        try:
            return verify.artifact_dir_snapshot(self.workspace.root, paths.implementation_artifacts)
        except verify.GitError as e:
            self.journal.append(
                "bundle-artifact-baseline-unavailable",
                story_key=task.story_key,
                attempt=task.attempt,
                error=str(e),
            )
            return None

    def _bundle_proof_exclude(self, task: StoryTask) -> tuple[str, ...]:
        """What the bundle's proof-of-work gate does not count as the session's
        work: the engine's own harvest append (:meth:`_harvest_gate_exclude`)
        and, for a T1 worker unit, the ledger its unit commit leaves out
        (:meth:`_unit_commit_excluded_paths`). A ledger edit there cannot land —
        the coordinator carries only the bundle's recorded close and harvest —
        so counting it would accept a bundle whose only work vanishes with the
        worktree. Every other run excludes the ledger exactly as before, so a
        sequential bundle's ledger-only reconciliation is still work.

        The unit-commit rels are relative to ``workspace.root``; under isolation
        that is the rebased ``paths.repo_root`` the gate's probe runs in."""
        return tuple(
            dict.fromkeys(
                (*self._harvest_gate_exclude(task), *self._unit_commit_excluded_paths(task))
            )
        )

    def _verify_dev_artifacts(self, task: StoryTask, result_json: dict | None):
        outcome = verify.verify_dev_bundle(
            task,
            self.workspace.paths,
            result_json,
            review_enabled=self._dev_review_enabled(),
            engine_written=self._bundle_proof_exclude(task),
            accept_statuses=self._bundle_success_statuses("dev"),
        )
        # The accepted artifact-only receipt (DW-273) is never silent: one row per
        # accepted attempt, mirroring `Engine._verify_dev_artifacts`'s
        # `park-proof-of-work-skipped`. `count` is the number of IGNORED files
        # under `implementation_artifacts` this ATTEMPT created or changed —
        # measured against the `_artifact_baseline` snapshot, since ignored paths
        # carry no git baseline to attribute against — never the directory's
        # whole listing. The bound is the park record's: the flag rides the
        # `passed()` return, so a receipt refused by the dw_ids cross-check inside
        # `verify_dev_bundle` records nothing, while the `[verify]` commands, the
        # review gate (`verify_review_bundle` still requires every id `done`) and
        # the commit all run AFTER this append and may still reject the attempt.
        if outcome.artifact_only_accepted:
            self.journal.append(
                "bundle-artifact-only-accepted",
                story_key=task.story_key,
                attempt=task.attempt,
                dw_ids=list(task.dw_ids),
                count=outcome.artifact_only_residue,
            )
        return outcome

    def _verify_reuse_supported(self) -> bool:
        """Sweeps reuse a green verify pass (``[verify] reuse_unchanged``) with a
        ledger carve-out.

        The engine itself writes the ledger between the passes: the dev leg's
        ``_post_dev_accepted_sync`` closes the bundle's entries AFTER the dev
        verify pass, and ``_verify_review`` re-closes them right before the
        review gate's commands. So the ledger is left out of both fingerprints
        (``_verify_reuse_exclude``) and pinned by content instead
        (``_verify_reuse_pins_ledger``): the gate reuses only when its ledger is
        the text the pass ran against, or exactly that text after this bundle's
        own close (``_verify_reuse_ledger_closed``). That own-close projection
        is accepted although the pass never read it. Any other ledger — a
        foreign edit, a read fault — declines (``ledger-mismatch`` /
        ``ledger-fault``)."""
        return True

    def _verify_reuse_exclude(self) -> tuple[str, ...]:
        """The deferred-work ledger, relative to the resolved ``workspace.root``
        (where both fingerprints are read). ``()`` when the ledger lies outside
        that root, or resolution faults: an unexcluded ledger the engine rewrites
        only declines the reuse (``tree-mismatch``), the safe direction, and an
        outside path is never spelled as a ``..`` pathspec."""
        try:
            ledger = self.workspace.paths.deferred_work.resolve()
            root = self.workspace.root.resolve()
        except (OSError, RuntimeError, ValueError):
            return ()
        try:
            rel = ledger.relative_to(root)
        except ValueError:
            return ()
        return (rel.as_posix(),)

    def _verify_reuse_pins_ledger(self) -> bool:
        return True

    def _verify_reuse_ledger_closed(self, task: StoryTask, text: str) -> str:
        """``text`` after ``_close_bundle_ledger_when_spec_status``'s close: the
        same pure fold ``mark_done_many_reopenable`` publishes, with the same
        date, note and operation id."""
        return deferredwork.apply_reopenable_close(
            text,
            task.dw_ids,
            self._today(),
            self._bundle_close_note(task),
            self._bundle_close_operation_id(task),
        )

    def _verify_review(self, task: StoryTask):
        # Generic bundle dev sessions are told not to edit deferred-work.md; the
        # orchestrator is the ledger writer. A follow-up review can rewrite the
        # ledger from its own snapshot and re-open entries that were already
        # closed after dev. Re-apply that idempotent closure immediately before
        # verify_review_bundle requires those entries. The distinct journal kind
        # makes "a review rewrote the ledger" greppable when diagnosing runs.
        if self._generic_dev() and task.spec_file:
            self._close_bundle_ledger_when_spec_status(
                task,
                task.spec_file,
                self._bundle_success_statuses("review"),
                kind="sweep-bundle-reclosed",
                site="bundle-reclose-locked",
            )
        # After the reclose, so the gate's ledger pin sees the closed ledger.
        # None on a real run; on an eligible skip-review gate it is the dev
        # pass's reuse request, or None after journalling its decline.
        reuse = self._review_reuse_request(task)
        outcome = verify.verify_review_bundle(
            task,
            self.workspace.paths,
            self.policy,
            on_results=self._review_command_sink(task),
            on_probes=self._review_probe_sink(task),
            accept_statuses=self._bundle_success_statuses("review"),
            reuse=reuse,
        )
        if outcome.ok:
            self._accept_review_artifact_source(task)
        return outcome

    def _operator_park_enabled(self) -> bool:
        # A bundle carries no sprint-status entry, so the pair a park is verified
        # against does not exist, and `verify_review_bundle` gates on closed dw
        # ids instead. Whether a deferred-work bundle can owe a human action is a
        # separate question from whether a story can; not answered here. The one
        # relaxation a bundle DOES get is the artifact-only receipt in
        # `verify.verify_dev_bundle` (DW-273), which is a gate-side receipt over
        # the artifacts dir, not a park: no status change, no waiver.
        return False

    def _commit_message(self, task: StoryTask) -> str:
        rendered = self._render_commit_template(task)
        if rendered is not None:
            return rendered
        return f"sweep {task.story_key}: {', '.join(task.dw_ids)} via bmad-loop"
