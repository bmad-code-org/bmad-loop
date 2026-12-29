"""The library-level read-model projection layer for the ``--json`` contract.

Domain object in, contract document dict out. Every builder here is a pure
projection — it reads an already-loaded domain object (a ``ValidationReport``, a
``RunState``, a list of ``Decision`` / ``RunInfo``) and returns the plain dict
that :mod:`bmad_loop.machine` serializes. No I/O, no process state, no printing,
no exit codes: the caller loads, this layer projects, ``machine.emit`` writes.

Each command owns its own ``*_SCHEMA_VERSION`` constant and obeys the pure-document
contract documented in :mod:`bmad_loop.machine` — one JSON object, additive-only
evolution, anything breaking bumps that command's version. Those constants live
here, next to the builders they version, because a field and its version bump are
one edit.

This mirrors the split :mod:`bmad_loop.probe` and :mod:`bmad_loop.diagnostics`
already make — one finding, two render targets — generalized to the commands whose
document is a dict rather than a rendered string. The point of the separation is
that the contract is not a CLI feature: a future non-CLI frontend (the planned web
backend) imports these builders directly and serializes them itself, never
shelling out to the CLI to parse its stdout. Keeping them in ``cli.py`` made the
library surface reachable only through ``argparse``, and made every new command's
document another few hundred lines of accretion in the dispatch module.

So: add a new command's builder here, not in ``cli.py``. ``cli.py`` re-imports
these names, which is what keeps ``cli.STATUS_SCHEMA_VERSION`` and friends
resolving for existing callers and tests.

Every name in this module is public, and a new builder must be too: the
projection surface *is* the API, so a leading underscore would say "do not
import this" about the one thing the module exists to be imported for. The
builders carried one until #212 only because they were born private inside
``cli.py``. ``run_token_totals`` is public for the same reason even though it
projects no document of its own — ``cmd_status`` calls it across the module
boundary to render text, and a private name imported by another module is the
contradiction this module is meant not to have. Keep genuinely intra-module
helpers private, as :mod:`bmad_loop.probe` and :mod:`bmad_loop.diagnostics` do.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import policy, runs
from .worksource import SOURCE_TICKETS, QueueMode

if TYPE_CHECKING:
    from .checks import ValidationReport
    from .model import RunState, StoryTask
    from .operatoractions import ParkedStory
    from .runs import RunInfo
    from .sweep import Decision


VALIDATE_SCHEMA_VERSION = 1


def validate_document(
    report: ValidationReport,
    mode: QueueMode,
    spec_folder: str,
    *,
    initiative: str = "",
    era: str = "",
    ticket_store: dict[str, str | None] | None = None,
) -> dict[str, object]:
    """The `validate --json` document: the verdict plus every check that produced it.

    ``mode`` is the source's ``validate_mode`` trait (``worksource``) — an open
    enum (``sprint``, ``stories``, ``tickets`` today) that a new source extends
    additively, without a schema bump: an existing value never changes meaning.
    ``initiative`` is the BMAD v7 active initiative a tickets run would drive
    ("" in the other modes, as ``spec_folder`` is outside stories mode); ``era``
    is the BMAD config shape the project resolved as (``v6``/``v7``, "" when the
    config failed to load). ``ticket_store`` is the classified ticket-store topology
    (``ticketstore.StoreTopology.to_dict``) in tickets mode, null when the store was
    not classified (refused, no initiative) and outside tickets mode.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps VALIDATE_SCHEMA_VERSION). ``ok`` is true when no
    finding has severity ``problem`` — warnings do not clear it — so it mirrors
    the exit code exactly. This is the first ``--json`` command that emits a whole
    document at rc 1: the nonzero code is the verdict being reported, not a
    failure to produce one (see machine.py on parsing non-empty stdout whatever
    the exit code).

    Four things a consumer has to know:

    - **``message`` is not contracted.** Several problems are a bare ``str(e)``
      from the config, policy, profile and sprint-status exceptions, so their
      wording moves with those modules. ``check`` is the only matchable identity;
      match on it, and read ``message``/``detail`` for humans.
    - **Absence is not a pass.** The gates are chained: if policy fails to load,
      ``profiles`` is empty and the binary, hook and base-skill gates contribute
      no finding at all. A check id missing from ``findings`` means "did not run",
      never "passed" — check ``ok`` for the verdict, not the absence of an id.
    - **``mux.backends-detected`` is gated on more than one registered backend**,
      so a lone-tmux host carries no backend inventory. Same rule as above. The one
      exception to its ``ok`` severity is a detection failure, which reports under
      the same id at ``warning`` and carries no ``detail`` at all — read the
      severity, never index ``detail["backends"]`` without a null check.
    - **``mux.selection`` is not gated on the reason.** It used to appear only for a
      forced ``env``/``policy`` choice and now names the reason wherever selection
      resolves. It is absent whenever no backend row is *selected*, which has three
      causes: a forced name matching no registered backend (``mux.preflight``
      carries that failure), a detection failure (the ``warning`` above carries
      it), and ``_select`` bottoming out at its historical tmux fallback with tmux
      unregistered (nothing else reports that — the inventory simply holds no
      selected row). Same rule as above.

    ``findings`` stays flat and in emission order rather than grouped by severity:
    grouping would destroy the cross-severity ordering (the order the gates ran)
    and turn "every non-ok finding" into a two-array concatenation.
    """
    return {
        "schema_version": VALIDATE_SCHEMA_VERSION,
        "ok": report.passed,
        "mode": mode,
        # "" rather than null in sprint mode, where a spec folder is inapplicable —
        # the same convention as list_document's paused_stage.
        "spec_folder": spec_folder if mode == "stories" else "",
        "initiative": initiative if mode == "tickets" else "",
        "era": era,
        "ticket_store": dict(ticket_store) if ticket_store and mode == "tickets" else None,
        "counts": report.counts(),
        "findings": [
            {
                "check": f.check,
                "severity": f.severity,
                "message": f.message,
                "detail": f.detail,
            }
            for f in report.findings
        ],
    }


CONFIRM_SCHEMA_VERSION = 1


def confirm_document(parked: list[ParkedStory]) -> dict[str, object]:
    """The `confirm --list --json` document: every story parked at
    `awaiting-operator`, in story-key order, with what each owes.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps CONFIRM_SCHEMA_VERSION). Nothing parked is a valid
    empty document with exit 0, never an error.

    Carries BOTH `confirmable` and the raw `spec_status`/`board_status` it is
    derived from. A consumer scripting confirmations only needs the boolean, but
    one triaging a stuck board needs to see which side disagreed — collapsing
    them would make the document say a story "cannot be confirmed" without ever
    saying what is wrong with it, and `drift` is prose, not something to branch
    on. `actions` is the SPEC's list where the spec is readable, matching what
    the text listing shows and what a human would be acknowledging.

    `resumable` marks a confirmation interrupted between its spec writes and its
    board write — a story `confirm` finishes rather than refuses, even though
    `confirmable` is False and `drift` reads like ordinary staleness. It ships
    with the raw `confirmation_recorded` it is derived from, for the same reason
    `confirmable` ships with the two statuses: a consumer triaging a stuck board
    has to be able to see WHICH reading made the boolean what it is.

    CONFIRM_SCHEMA_VERSION deliberately stays 1. Evolution here is additive-only
    (machine.py), new fields may appear, and no field has changed presence or
    type. One value semantic did move with #356, stated honestly: `commit` is now
    DERIVED from the park record's git history rather than stored at park time
    (the committed record cannot contain its own sha), so it can be `""` for a
    record not yet in any commit — a consumer that pinned "always 40 hex chars"
    must treat empty as "no provenance", which the field always could express.

    `followup_review_recommended` is the build session's follow-up review
    recommendation at park time, a pass the park skipped and the operator still
    owes after confirming. It is a real bool for a park recorded with it and null
    for a record that predates the field: unknown, deliberately not false."""
    return {
        "schema_version": CONFIRM_SCHEMA_VERSION,
        "parked": [
            {
                "story_key": p.story_key,
                "actions": list(p.actions),
                "spec_file": str(p.spec_path) if p.spec_path is not None else None,
                "spec_status": p.spec_status,
                "board_status": p.board_status,
                "commit": p.commit,
                "run_id": p.run_id,
                "parked_at": p.parked_at,
                "confirmable": p.confirmable,
                "confirmation_recorded": p.confirmation_recorded,
                "resumable": p.resumable,
                "drift": p.drift(),
                "followup_review_recommended": p.followup_review_recommended,
            }
            for p in parked
        ],
    }


DECISIONS_SCHEMA_VERSION = 1


def decisions_document(pending: list[Decision]) -> dict[str, object]:
    """The `decisions --json` document: every pending decision, in DW order.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps DECISIONS_SCHEMA_VERSION). A pure projection of
    pending_missed_decisions(), and a lossless one — unlike the `--list` text,
    which drops `context` outright and shows only key/label/effect of each
    option, hiding the `intent`/`resolution`/`bundle_name` that decide what a
    sweep actually builds or writes. A caller answering by policy needs those,
    so the document carries the whole dataclass.

    `recommended` is the derived form of the decision's `recommendation` key,
    so a consumer never has to cross-reference two fields (the text encodes it
    as a "(recommended)" suffix on a free-text line). Exactly one option
    carries it when the recommendation names a real key. Nothing pending is a
    valid empty document with exit 0, never an error.
    """
    return {
        "schema_version": DECISIONS_SCHEMA_VERSION,
        "decisions": [
            {
                "id": d.id,
                "question": d.question,
                "context": d.context,
                "recommendation": d.recommendation,
                "options": [
                    {
                        "key": opt.key,
                        "label": opt.label,
                        "effect": opt.effect,
                        "intent": opt.intent,
                        "resolution": opt.resolution,
                        "bundle_name": opt.bundle_name,
                        "recommended": opt.key == d.recommendation,
                    }
                    for opt in d.options
                ],
            }
            for d in pending
        ],
    }


STATUS_SCHEMA_VERSION = 1


def run_token_totals(state: RunState) -> tuple[int, int, float]:
    """Run-level token totals as ``(raw, weighted, weight)``.

    The weight is the run's persisted snapshot — never live policy — so the
    figures match what the run actually enforced; the TUI and the run summary
    agree (see Engine.summary). Weighted is the sum of per-task weighted
    totals (sum-of-rounds), never a weighted_total of the summed counters:
    two tasks of 101 cache reads at weight 0.5 weigh 50 + 50 = 100, not
    round(202 * 0.5) = 101.
    """
    weight = state.cache_read_weight()
    raw = sum(t.tokens.total for t in state.tasks.values())
    weighted = sum(t.tokens.weighted_total(weight) for t in state.tasks.values())
    return raw, weighted, weight


def _ticket_projection(task: StoryTask) -> dict[str, object] | None:
    """A task's ``ticket`` object in the status document: the ticket-tree identity
    the unit was dispatched for (its persisted :class:`~bmad_loop.model.TicketBinding`)
    and the shared-store writes still owed after its code landed. None for a task
    with no binding — every sprint, stories and sweep unit."""
    binding = task.ticket
    if binding is None:
        return None
    return {
        "ref": binding.ref,
        "id": binding.id,
        "epic_slug": binding.epic_slug,
        "epic_id": binding.epic_id,
        "title": binding.title,
        # the absolute plan path `find` named at the pick, verbatim
        "plan": binding.plan,
        "done_pending": task.ticket_done_pending,
        # the owed park's `blocked_reason`, or null when no park is owed
        "park_pending": task.ticket_park_pending or None,
        # `mark_done = "never"` in a store repository: only the plan's commit is owed
        "commit_pending": task.ticket_commit_pending,
    }


def _tickets_projection(state: RunState) -> dict[str, object] | None:
    """The run-level ``tickets`` object: the initiative the run is pinned to (and,
    for a parent's child, the parent), its ``--epic`` selector, the classified
    ticket store and the epic closures it recorded. None unless the run's source
    is ``tickets``."""
    if state.source != SOURCE_TICKETS:
        return None
    return {
        "initiative": state.initiative,
        "initiative_folder": state.initiative_folder,
        # the parent initiative whose child this run builds, or null
        "parent_initiative": state.parent_initiative,
        # the `--epic` selector as an epic slug, or null for every epic
        "epic_filter": state.ticket_epic_filter or None,
        # `ticketstore.StoreTopology.to_dict`, or null when none was recorded
        "store_topology": dict(state.store_topology) if state.store_topology else None,
        "epic_closures": dict(state.ticket_epic_closures),
        "epic_closures_acked": list(state.ticket_epic_closure_acked),
    }


def _worker_projection(state: RunState, key: str) -> dict[str, object] | None:
    """A task's ``worker`` object in the status document: the coordinator's
    ``workers`` record for the unit, copied verbatim, or None when no worker run
    was dispatched for it (every serial run's tasks)."""
    record = state.workers.get(key)
    if record is None:
        return None
    return {
        "slot": record.get("slot"),
        "run_id": record.get("run_id"),
        "dispatch_seq": record.get("dispatch_seq"),
        "dispatch_base": record.get("dispatch_base"),
        "state": record.get("state"),
    }


def status_document(state: RunState, *, graceful_stop_pending: bool = False) -> dict[str, object]:
    """The `status --json` document: the stable machine-readable contract.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps STATUS_SCHEMA_VERSION), unlike the human-readable
    status text, which is best-effort and free to change. Everything here is
    derived from state.json alone — never from live policy or other project
    files — so a consumer can reproduce the document, and the weight matches
    what the run actually enforced (see run_token_totals). The one exception is
    ``graceful_stop_pending``: liveness plus a *graceful*-mode stop-request
    control file is not in state.json, so the caller supplies it (default False
    keeps the builder a pure projection); ``status`` itself is unaffected. The
    mode read is exact — a lodged hard request (#319) is a stop in flight, not a
    graceful stop pending, and reports False here.

    Two adapter-identity keys (#153 phase 3), both derived from the snapshot and
    the recorded sessions — never live policy — and deliberately named apart:

    - Run-level ``adapters`` is the *configured-resolved* identity: the
      dev/review/triage/retro adapter the run's ``policy_snapshot`` resolves to, via
      :func:`policy.adapter_policy_from_snapshot` + ``AdapterPolicy.resolved`` so
      the stage-inheritance rules are the canonical ones, not re-derived here.
      ``None`` when the snapshot carries no rebuildable ``[adapter]`` block (a run
      that predates adapter stamping) — distinct from an all-``claude`` default.
    - Per-task ``adapters_used`` is the *actually-recorded* identity: the last
      stamped :class:`~bmad_loop.model.SessionRecord` per role in the task's
      sessions, ``{role: {"name", "model"}}``. ``{}`` for a task whose sessions
      predate stamping (``adapter == ""``). Configured need not equal used — a
      policy edited mid-run, or a role that never ran, diverge.
      ``models_used`` (additive, no schema bump) lists the models that record was
      observed to run, present only when non-empty; ``model`` stays configured.
    - Per-task ``tokens_by_model`` (additive, no schema bump) re-cuts the task's
      session usage by observed model: each session record's ``tokens_by_model``
      summed field-wise per model (first-seen order; ``<unattributed>`` holds
      usage a parser could not pin), present only when non-empty. Diagnostic —
      it never feeds ``tokens``, and sums to it only when every session was split.

    Tickets mode adds two keys, additive with no schema bump: per task
    ``ticket`` (:func:`_ticket_projection`, null for a task with no ticket) and
    run-level ``tickets`` (:func:`_tickets_projection`, null unless ``source`` is
    ``tickets``). Both are always present. ``epic`` stays an int: a tickets unit's
    is 0, as a stories or sweep unit's is, and its epic is named by
    ``ticket.epic_slug``. A plan's live ``status`` is not projected — it is not
    in state.json; the text board reads it from the tree.

    Per task ``dev_usage_relaunches`` / ``review_usage_relaunches`` (additive, no
    schema bump) count the uncharged usage-limit relaunches inside ``attempt`` /
    ``review_cycle``, so an attempt past ``max_dev_attempts`` is explained.

    Parallel fan-out adds run-level ``max_parallel``
    (:meth:`~bmad_loop.model.RunState.max_parallel_snapshot`, 1 for a serial run),
    ``in_flight`` (:meth:`~bmad_loop.model.RunState.in_flight_keys`, the story
    keys whose worker run is still building, in dispatch order), ``draining``
    (the persisted drain record, or null when the coordinator is admitting),
    ``recut_pending`` (the units re-cut after their integration candidate
    failed and not yet re-dispatched, in re-cut order; ``[]`` otherwise),
    ``worker_of`` and ``worker_slot`` (the coordinator run id and 1-based slot
    when this run is itself a worker run, else null), and per task ``worker``
    (the coordinator's record of the worker run building that unit, copied
    verbatim from this state.json, or null). Additive, no schema bump; all are
    always present. Per task ``recut_count`` (how many times that unit was
    re-cut) is present only on a re-cut unit. ``paused_story_key`` keeps
    meaning the story the pause names — on a coordinator that is the drain's
    trigger, not every in-flight unit.
    The worker run's own state.json is never read here: a consumer follows
    ``worker.run_id`` to the worker's own ``status --json``.
    """
    raw_total, weighted_total, weight = run_token_totals(state)
    adapter_policy = policy.adapter_policy_from_snapshot(state.policy_snapshot)
    adapters: dict[str, dict[str, str]] | None = None
    if adapter_policy is not None:
        adapters = {}
        for role in ("dev", "review", "triage", "retro"):
            resolved = adapter_policy.resolved(role)
            adapters[role] = {"name": resolved.name, "model": resolved.model}
    if state.finished:
        status = "finished"
    elif state.paused:
        status = "paused"
    elif state.crashed:
        status = "crashed"
    elif state.stopped:
        status = "stopped"
    else:
        status = "in-progress"
    tasks: list[dict[str, object]] = []
    for key, task in state.tasks.items():
        tokens = task.tokens.to_dict()
        tokens["raw"] = task.tokens.total
        tokens["weighted"] = task.tokens.weighted_total(weight)
        # Last stamped session per role wins (iteration is chronological); a role
        # whose only sessions predate stamping (adapter "") contributes nothing.
        # `models_used` (observed SessionRecord.models) only when non-empty;
        # `model` stays the configured value.
        adapters_used: dict[str, dict[str, object]] = {}
        for record in task.sessions:
            if record.adapter:
                used: dict[str, object] = {"name": record.adapter, "model": record.model}
                if record.models:
                    used["models_used"] = list(record.models)
                adapters_used[record.role] = used
        by_model: dict[str, dict[str, int]] = {}
        for record in task.sessions:
            for model, usage in record.tokens_by_model.items():
                counts = by_model.setdefault(model, {})
                for name, value in usage.to_dict().items():
                    counts[name] = counts.get(name, 0) + value
        task_doc: dict[str, object] = {
            "story_key": key,
            "epic": task.epic,
            "phase": str(task.phase),
            "attempt": task.attempt,
            "review_cycle": task.review_cycle,
            # uncharged usage-limit relaunches (#959) refunded out of
            # `attempt` / `review_cycle`; additive, no schema bump.
            "dev_usage_relaunches": task.dev_usage_relaunches,
            "review_usage_relaunches": task.review_usage_relaunches,
            "tokens": tokens,
            # engine-recorded worked time: seconds across every attempt, seconds
            # since the work last started over, and the wall epoch of the stretch
            # the engine is timing now; null when untracked (a run recorded
            # before worked time) or, for worked_since, while no stretch is open.
            # Additive, no schema bump.
            "worked_s": task.worked_s,
            "restart_worked_s": task.restart_worked_s,
            "worked_since": task.worked_since,
            "commit_sha": task.commit_sha,
            "defer_reason": task.defer_reason,
            # the recovery ref a rolled-back attempt's work was parked on, or
            # null. Reported verbatim from state.json — never re-validated
            # against git here (retention may since have pruned it).
            "preserve_ref": task.preserve_ref,
            # the build session's follow-up review recommendation; a park
            # skips that pass, so a parked story still owes it after confirm.
            "followup_review_recommended": task.followup_review_recommended,
            "adapters_used": adapters_used,
            "ticket": _ticket_projection(task),
            **(
                {
                    "repositories": {
                        name: {k: r[k] for k in ("base", "target", "commit", "landed") if k in r}
                        for name, r in task.code_repos.items()
                    }
                }
                if task.code_repos
                else {}
            ),
            "worker": _worker_projection(state, key),
        }
        # per observed model (DW-618): present only when a session was split
        if by_model:
            task_doc["tokens_by_model"] = by_model
        # parallel re-cut: present only on a unit the coordinator re-cut
        if task.recut_count is not None:
            task_doc["recut_count"] = task.recut_count
        tasks.append(task_doc)
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "run_id": state.run_id,
        "run_type": state.run_type,
        "source": state.source,
        "started_at": state.started_at,
        "status": status,
        "finished": state.finished,
        "stopped": state.stopped,
        "graceful_stop_pending": graceful_stop_pending,
        "crashed": state.crashed,
        "crash_error": state.crash_error,
        "paused_stage": state.paused_stage,
        "paused_reason": state.paused_reason,
        "paused_story_key": state.paused_story_key,
        "cache_read_weight": weight,
        "tokens": {
            "raw": raw_total,
            "weighted": weighted_total,
        },
        "adapters": adapters,
        # auto-sweep triggers the run did not deliver, trigger -> reason slug
        # (model.SWEEP_REFUSED_*). Always present, `{}` when nothing was refused:
        # a key that appears only on the failing run makes "absent" ambiguous
        # between "swept fine" and "old state.json". Additive per machine.py, so
        # STATUS_SCHEMA_VERSION does not move.
        "sweeps_refused": dict(state.sweeps_refused),
        "tickets": _tickets_projection(state),
        # parallel fan-out (additive, no schema bump): see the docstring
        "max_parallel": state.max_parallel_snapshot(),
        "in_flight": state.in_flight_keys(),
        "draining": dict(state.draining) if state.draining else None,
        "recut_pending": list(state.recut_pending),
        "worker_of": state.worker_of,
        "worker_slot": state.worker_slot,
        "tasks": tasks,
    }


LIST_SCHEMA_VERSION = 1


def list_document(infos: list[RunInfo], listing_fault: str | None = None) -> dict[str, object]:
    """The `list --json` document: one entry per run, oldest first.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps LIST_SCHEMA_VERSION). A pure projection of
    discover_runs(): status is its liveness-aware vocabulary
    (running|paused|finished|stopped|crashed|interrupted|unknown), and runs
    whose state.json fails to parse are included (run_type "?", started_at "",
    status "unknown") — enumeration scripts must see them. `ref` is
    runs.short_ref(run_id), derived from the id — stable, not positional.
    paused_stage is "" unless status is "paused". An empty runs dir is a valid
    empty document with exit 0, never an error.

    `listing_fault` is ``null`` for a complete listing, else what could not be
    read (DW-468): an unreadable runs dir — whose ``runs: []`` then means "could
    not list", not "no runs" — or run dirs left out because their state could
    not be stat'd. Additive, no schema bump; exit stays 0 (the text mode warns
    on stderr).

    ``worker_of`` / ``worker_slot`` name the coordinator run and 1-based slot of
    a parallel fan-out worker run, null for every other run. The list stays
    flat and oldest first (the text mode nests worker runs under their parent).
    Additive, no schema bump.
    """
    return {
        "schema_version": LIST_SCHEMA_VERSION,
        "runs": [
            {
                "ref": runs.short_ref(ri.run_id),
                "run_id": ri.run_id,
                "run_type": ri.run_type,
                "started_at": ri.started_at,
                "status": ri.status,
                "paused_stage": ri.paused_stage,
                "worker_of": ri.worker_of or None,
                "worker_slot": ri.worker_slot,
            }
            for ri in infos
        ],
        "listing_fault": listing_fault,
    }


CLEANUP_SCHEMA_VERSION = 2


def cleanup_document(
    *,
    dry_run: bool,
    killed: list[str],
    live: list[str],
    unknown: set[str],
    windows: list[str],
    windows_survived: list[str],
    windows_unverifiable: list[str],
    scan_error: str | None = None,
    windows_undetermined: list[str] | None = None,
    legacy_leftovers: list[str] | None = None,
    legacy_unverified: list[str] | None = None,
    legacy_kill_commands: dict[str, str | None] | None = None,
    sessions_scan_error: str | None = None,
    superseded_ctl_unverified: list[str] | None = None,
    superseded_ctl_sessions: list[str] | None = None,
) -> dict[str, object]:
    """The `cleanup --json` document: the multiplexer artifacts this invocation
    removed, or — under ``--dry-run`` — would remove.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps CLEANUP_SCHEMA_VERSION). Plan and outcome share one
    shape: the lists mean the same thing either way and `dry_run` alone says
    whether it happened, so a caller can diff a preview against the real run.
    `sessions.removed` holds run ids (the session name is `bmad-loop-<id>`),
    `ctl_windows.removed` holds window names. `unverifiable_pid` is the subset
    of `sessions.removed` whose engine liveness could not be proven — the text
    mode's stderr warning, carried in the document so JSON mode leaves stderr
    empty. It never blocks cleanup: pruning kills the tmux session, never the
    engine pid. Nothing to clean up is a valid document of empty lists at
    exit 0, never an error.

    `ctl_windows` is a three-way partition, disjoint by window id (the values
    are names): `removed` was verified gone after the kill, `survived` was still
    listed, and `unverifiable` is a kill whose outcome could not be probed at
    all. Schema 2 narrowed `removed` from "a kill was attempted" to "the window
    is verifiably gone" (#435) — a meaning change, hence the version bump rather
    than a bare field addition. Under `--dry-run` nothing is killed, so `removed`
    is the would-close plan and the other two are empty — the shared
    plan/outcome shape holds, with `dry_run` still the field that says which one
    you are holding.

    `ctl_windows.scan_error` is the candidate scan failing before any window was
    chosen or killed: the three arms are empty and mean "no answer", not
    "verified empty". Without it, a failed preflight is indistinguishable from a
    clean scan that found nothing — automation reading the document would accept
    the empty partition and skip cleanup it still owes. The `unverifiable_pid`
    precedent: the degradation travels in the document, not only on stderr.
    `null` when the scan reported no failure — which is as much as this document
    can promise: the seam's listing call degrades a transport fault to an empty
    listing by contract (the sentinel-returner half of the multiplexer seam), so
    that one fault mode still reads as an empty scan. The same documented
    ceiling as prune_ctl_windows' post-kill probe; narrowing it is seam work,
    not a document field.

    `ctl_windows.undetermined` holds the names of windows the scan kept open
    because it could not read whether their own command is still running
    (#876): a prune closes a window only once its screen shows the park banner,
    so these are neither planned nor killed, and the next cleanup asks again.
    Outside the three-way partition. Additive, no schema bump; the text mode
    prints each with its reason on stderr.

    `sessions.legacy_leftovers` is the migration's remainder: session NAMES (not
    run ids — the control session has no run id) that a legacy multiplexer
    registry still holds and that cleanup deliberately did not remove. Additive,
    so no schema bump: a consumer that does not know the key reads exactly what it
    read before. Empty on every platform and every already-migrated machine. See
    `runs.legacy_registry_leftovers` for what qualifies and why; the text mode
    prints the same list on stderr, the `unverifiable_pid` precedent.

    `sessions.legacy_unverified` is one line per legacy registry that could not
    be asked at all (DW-469) — no backend could be selected, or a registry's
    listing raised — so `legacy_leftovers: []` beside a non-empty
    `legacy_unverified` means "not looked at", not "nothing left". Additive, no
    schema bump; the text mode prints each line on stderr.

    `sessions.superseded_ctl_sessions` names each pre-upgrade control session
    an earlier release minted for this project in its own registry (#733),
    as listed. That registry is no legacy one, so these are never in
    `legacy_leftovers` (#917). Additive, no schema bump; the text mode names
    each on stderr.

    `sessions.legacy_kill_commands` maps each session in
    `superseded_ctl_sessions` to the paste-ready command that ends it, or to ``null`` when the backend is
    not psmux and no command can be spelled for it. No bmad-loop command
    addresses such a session, so this is the only way out; run it once every
    window in it has parked. A session a run may own (a run dir exists for the
    id its name spells, or the session carries a session-level project tag,
    #915) gets no command and is left out, though `superseded_ctl_sessions`
    still names it; a check that could not be made withholds it too. Additive, no
    schema bump; the text mode prints each on stderr.

    `sessions.superseded_ctl_unverified` is one line per check on this
    project's own registry for a pre-upgrade control session that could not be
    made (#915): the scan for it (its name could not be derived, or the
    registry could not be listed), or a check that withholds its command (a
    runs dir or a session-tag listing that faulted). That registry is no legacy
    one, so this is not `legacy_unverified`. Additive, no schema bump; the text
    mode prints each line on stderr.

    `sessions.scan_error` is present only when the session listing could not
    see this project's sessions (#864): the backend is unavailable while a run
    of this project is or may be alive (`runs.session_scan_error`). `removed` and
    `live` beside it then mean "no answer", not "verified empty". Absent, not
    `null`, when there is nothing to report, so every document emitted before
    the key existed is still a valid one. Additive, no schema bump; separate
    from `ctl_windows.scan_error`, which is the other half's scan. The text
    mode prints it on stderr.

    `sessions.removed` did NOT get the same treatment and is still the pre-kill
    prunable partition — an *attempted* kill, since `kill_session` is best-effort
    and silent in exactly the way `kill_window` is. #435 narrowed the windows
    half only; read the sessions half with that in mind.
    """
    sessions: dict[str, object] = {
        "removed": list(killed),
        "live": list(live),
        "unverifiable_pid": sorted(unknown),
        "legacy_leftovers": list(legacy_leftovers or []),
        "legacy_unverified": list(legacy_unverified or []),
        "legacy_kill_commands": dict(legacy_kill_commands or {}),
        "superseded_ctl_sessions": list(superseded_ctl_sessions or []),
        "superseded_ctl_unverified": list(superseded_ctl_unverified or []),
    }
    if sessions_scan_error is not None:
        sessions["scan_error"] = sessions_scan_error
    return {
        "schema_version": CLEANUP_SCHEMA_VERSION,
        "dry_run": dry_run,
        "sessions": sessions,
        "ctl_windows": {
            "removed": list(windows),
            "survived": list(windows_survived),
            "unverifiable": list(windows_unverifiable),
            "scan_error": scan_error,
            "undetermined": list(windows_undetermined or []),
        },
    }


CLEAN_SCHEMA_VERSION = 1


def clean_document(
    *,
    dry_run: bool,
    retain: int,
    cleanup_policy: policy.CleanupPolicy,
    freed_bytes: int,
    worktrees: list[str],
    trimmed: list[str],
    archived: list[str],
    deleted: list[str],
    protected: list[str],
    unverifiable_pid: list[str],
    state_dirs_swept: int,
    listing_fault: str | None = None,
    worktree_faults: list[str] | None = None,
    state_dir_fault: str | None = None,
) -> dict[str, object]:
    """The `clean --json` document: the disk this invocation reclaimed, or —
    under ``--dry-run`` — would reclaim.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps CLEAN_SCHEMA_VERSION). Plan and outcome share one
    shape: the lists mean the same thing either way and `dry_run` alone says
    whether it happened, so a caller can diff a preview against the real run.

    `freed_bytes` is a raw integer — the text mode's `~1.2MB` is a rendering of
    this number, and formatting is the renderer's job. It is the same estimate
    the text prints: measured before mutating (so it holds under --dry-run) and
    approximate by construction, since it sums whole run dirs for archive/delete
    but only the trimmed scaffolding (`runs.heavy_run_entries`) for a trim.

    Every list names items the text enumerates or counts: `worktrees` holds
    absolute worktree paths, the rest hold run ids. `protected` is the runs left
    untouched — `--keep`-listed, non-terminal, or carrying a live agent session,
    which protects a run wherever it sits relative to the retention window
    (reclaiming it would strand the session, #419) — which the text reports only
    as a count. `unverifiable_pid` is the subset
    of touched runs whose engine liveness could not be proven; it is the text
    mode's stderr warning, carried in the document so JSON mode leaves stderr
    empty, and it never blocks reclamation.

    `policy.retain` is the *effective* window — `--retain` when given, else
    `[cleanup] run_retention`. The other three are the configured policy as
    loaded. Note `--hard` overrides `archive_old` for this invocation only, so
    it does not change the reported value; the outcome shows in `deleted`.

    `state_dirs_swept` counts the orphaned out-of-tree control-plane dirs the
    invocation reclaimed (#494) — run state dirs under the user-scoped state root
    with no run dir left to own them. A count rather than a list, because that is
    exactly what the text mode reports and the paths name a location outside the
    project that no caller acts on per-item. It is an additive field on the
    existing schema version: a v1 consumer reads every field it already knew.
    Those dirs hold only consumed event files, so their bytes are not in
    `freed_bytes` — an accepted under-count of a few kilobytes at most.

    `listing_fault` is ``null`` when every run dir was read, else what could not
    be (DW-468): an unreadable runs dir, or run dirs whose state could not be
    stat'd. Those runs are in no list — never reclaimed, never counted toward
    retention — so without it an unreadable runs dir documents as "nothing to
    reclaim". The text mode's stderr warning; additive, no schema bump.

    `worktree_faults` holds one ``"<run id>: <fault>"`` line per touched run whose
    worktree reconcile was incomplete — git would not list worktrees, or a failed
    removal left one on disk — and `state_dir_fault` is ``null`` unless the
    orphaned state-dir sweep could not run or skipped entries (DW-470). Without
    them either fault documents as nothing orphaned, `state_dirs_swept: 0`. The
    text mode's stderr warnings; additive, no schema bump.
    """
    return {
        "schema_version": CLEAN_SCHEMA_VERSION,
        "dry_run": dry_run,
        "policy": {
            "retain": retain,
            "retention_days": cleanup_policy.retention_days,
            "archive_old": cleanup_policy.archive_old,
            "trim_artifacts": cleanup_policy.trim_artifacts,
        },
        "freed_bytes": freed_bytes,
        "worktrees": list(worktrees),
        "trimmed": list(trimmed),
        "archived": list(archived),
        "deleted": list(deleted),
        "protected": list(protected),
        "unverifiable_pid": list(unverifiable_pid),
        "state_dirs_swept": state_dirs_swept,
        "listing_fault": listing_fault,
        "worktree_faults": list(worktree_faults or ()),
        "state_dir_fault": state_dir_fault,
    }


PLUGINS_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class PluginRow:
    """One discovered plugin as `plugins --json` reports it (#496/#497).

    ``status`` is the grant vocabulary: ``granted`` (the recorded digest matches
    the dir), ``ungranted`` (no record), ``mismatch`` (the dir moved or changed
    since the grant), ``stale`` (granted, but its executable surface is gone),
    ``missing`` (a grant no discovered plugin claims — its dir was deleted or
    moved, or a builtin answers to its name; the surface flags are then all
    false), ``unreadable`` (a granted dir that cannot be hashed), or ``n/a`` (no
    grant applies: a builtin/entry-point plugin, or a project plugin with no
    executable surface and no grant). ``enabled`` is literal membership in
    ``[plugins] enabled``; ``active`` is whether a launch would run the plugin."""

    name: str
    origin: str
    path: str
    hooks: bool
    workflows: bool
    python: bool
    seeds: bool
    grant_required: bool
    status: str
    enabled: bool
    active: bool
    pinned_digest: str | None
    current_digest: str | None
    changed: tuple[str, ...] = ()


def plugins_document(rows: list[PluginRow], store_fault: str | None = None) -> dict[str, object]:
    """The `plugins --json` document: every discovered plugin and its trust grant.

    Obeys the pure-document contract in machine.py (additive-only evolution;
    anything breaking bumps PLUGINS_SCHEMA_VERSION). A pure projection of the
    registry's launch verdicts (`registry.preflight`) plus the digests: no plugin
    code runs to build it. ``path`` is the grant key — the plugin dir's POSIX
    relpath from the code root. ``pinned_digest`` is the recorded grant's (``null``
    without one); ``current_digest`` is the dir's digest now, for any plugin that
    needs a grant (``null`` when it cannot be read, or none applies). ``changed``
    lists the relpaths a ``mismatch`` differs in.

    ``store_fault`` is ``null`` when the grant store read cleanly (or does not
    exist), else what could not be read — every row is then judged as ungranted,
    exactly as a launch would. Exit stays 0 either way: `validate` owns the verdict.
    """
    return {
        "schema_version": PLUGINS_SCHEMA_VERSION,
        "plugins": [
            {
                "name": r.name,
                "origin": r.origin,
                "path": r.path,
                "surface": {
                    "hooks": r.hooks,
                    "workflows": r.workflows,
                    "python": r.python,
                    "seeds": r.seeds,
                },
                "grant_required": r.grant_required,
                "status": r.status,
                "enabled": r.enabled,
                "active": r.active,
                "pinned_digest": r.pinned_digest,
                "current_digest": r.current_digest,
                "changed": list(r.changed),
            }
            for r in rows
        ],
        "store_fault": store_fault,
    }
