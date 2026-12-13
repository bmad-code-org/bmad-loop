"""The parallel fan-out coordinator's pure half: worker records, slots, hold
reasons and the classification of an observed worker run.

A tickets run with ``[scm] max_parallel > 1`` (and worktree isolation, one
branch per story, a non-ff merge strategy) becomes a *coordinator*: it admits
ready tickets, builds each in its own *worker run* (a separate ``bmad-loop run``
process, `workerrun`), and integrates the built units itself, strictly in
dispatch order, through the integration lane. This module holds the decisions
that need no I/O; :mod:`bmad_loop.coordinator_io` is the I/O half (spawning,
liveness, outcome reads, adopting a worker's unit), and
:meth:`bmad_loop.tickets_engine.TicketsEngine._coordinate` is the loop.

A :class:`WorkerRecord` is the coordinator's durable view of one worker run,
persisted in ``RunState.workers`` keyed by story key. Its ``state`` moves
``running`` → (``built`` | ``deferred`` | ``paused`` | ``dead``) once the worker
exits, and a built/deferred unit becomes ``integrated`` once the lane retires
it. ``stopped`` is a worker the coordinator stopped. ``faulted`` is an exited
worker whose outcome the coordinator could not take — an unreadable
``worker-outcome.json``, or a BUILT/DEFERRED unit whose adoption was refused —
so it drains like a paused one, and the resume retries it. ``recut`` is a
worker whose unit was built, but whose integration candidate conflicted, so
the coordinator re-cut it (:func:`decide_recut`): the unit waits in
``RunState.recut_pending`` to be re-dispatched from the current target, and the
record names no live process. A ``paused`` record
keeps its worker's pause stage (``pause_stage``): an escalation is answered by
``bmad-loop resolve <worker>``, an approval stage (:data:`APPROVAL_STAGES`) only
by the operator's own ``bmad-loop resume <worker>`` — a coordinator resume never
resumes it, or it would approve a plan nobody reviewed — and any other pause by
the coordinator's resume.

A *drain* (:class:`Drain`, persisted as ``RunState.draining``) is how the
coordinator stops without cancelling work: it admits nothing more, lets every
running worker reach its built or terminal boundary, adopts and persists each
outcome, integrates what the lane can in dispatch order (a paused worker's
placeholder at the lane head holds everything behind it), then pauses or
stops. Its triggers are a worker run that paused, died or faulted, a pause
raised by the coordinator's own lane step, a graceful stop request, and a
config-digest drift. :func:`merge_drain` keeps the strongest (``pause`` ==
``usage-limit`` == ``policy-drift`` > ``stop``; a tie keeps the first, so the
first pause cause names the pause and a second usage-limited worker never
pauses the run again), and :func:`drain_pause` words the one pause it settles
into. A pause the lane raises is recorded on the drain apart from its cause
(:class:`LanePause`, the first one kept): it freezes the lane until the resume
and is the pause the drain settles into, with any blocking worker run still
named in its reason; :func:`drain_usage_facts` gives a settled pause usage-limit
facts only when it is itself a usage-limit pause. A usage-limit drain with no
lane pause (:func:`is_usage_limit_drain`) is answered in one gesture:
``bmad-loop resolve <parent>`` re-arms each usage-limited worker run
(:func:`usage_limited_workers`) through that worker's own resolve, then resumes
the parent.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast, get_args

from .escalation import USAGE_LIMIT_REASON_PREFIX
from .model import (
    PAUSE_ESCALATION,
    PAUSE_PLAN_CHECKPOINT,
    PAUSE_SPEC_APPROVAL,
    PAUSE_WORKER_DRAIN,
)

WorkerState = Literal[
    "running",
    "built",
    "deferred",
    "paused",
    "dead",
    "stopped",
    "faulted",
    "integrated",
    "recut",
]
WORKER_STATES: Final[frozenset[str]] = frozenset(get_args(WorkerState))

# Why the coordinator did not admit a ready ticket this tick (journaled as
# `admission-held`, once per (ticket, reason) per process).
HOLD_PREREQUISITE_PENDING: Final = "prerequisite-pending"
"""An ``after`` prerequisite is dispatched but not integrated yet."""
HOLD_EPIC_BARRIER: Final = "epic-barrier"
"""Units of another epic are pending integration: an epic is entered only at zero
pending, where the sequential pick runs the epic-boundary gate."""
HOLD_PICK_HALT: Final = "pick-halt"
"""The pick over the admissible rows stopped at a halt or a skip."""
HOLD_PICK_PAUSE: Final = "pick-pause"
"""A pick-time gate (dirty initiative, tree lookup, ignored plan, ledger gate)
would pause on the next ticket; it waits until nothing is pending."""
HOLD_DRAINING: Final = "draining"
"""A worker run paused, died or faulted: nothing new is admitted."""
HOLD_MAX_STORIES: Final = "max-stories"
"""The run's ``--max-stories`` cap is reached."""
HOLD_POLICY_DRIFT: Final = "policy-drift"
"""The coordinator's config digest no longer matches the run's trusted digest:
a new worker would refuse it."""
HOLD_OVERLAP_SERIALIZED: Final = "overlap-serialized"
"""The unit's scope (a ticket epic, or the whole sweep) was latched to serial
after a unit in it was re-cut, and another unit of that scope is still in
flight, queued for integration, or waiting to be re-dispatched."""

_SETTLED: Final[frozenset[str]] = frozenset({"built", "deferred"})

APPROVAL_STAGES: Final[frozenset[str]] = frozenset({PAUSE_PLAN_CHECKPOINT, PAUSE_SPEC_APPROVAL})
"""The worker pause stages that gate on a human approval (a plan checkpoint,
including the owed plan review that reuses its stage, and a spec approval).
Resuming such a worker IS the approval, so only the operator's own
``bmad-loop resume <worker>`` may do it, never the coordinator's resume."""


@dataclass(frozen=True)
class WorkerRecord:
    """One worker run as the coordinator tracks it. ``pid`` is 0 until the
    process is spawned; ``pid_identity`` is that process's identity
    (`ProcessHost.identity`) sampled at spawn, None when unknown (a record
    written before it was kept, or a host that cannot read one), so a reused pid
    is never taken for the worker; ``detail`` is operator-facing free text kept in state
    only (a pause reason, or why the worker ended without an outcome);
    ``pause_stage`` is a ``paused`` worker's own pause stage ("" when unknown or
    not paused), which picks its remedy (`drain_pause`)."""

    story_key: str
    run_id: str
    slot: int
    pid: int
    dispatch_seq: int | None
    dispatch_base: str
    state: WorkerState
    detail: str = ""
    pause_stage: str = ""
    pid_identity: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """The persisted shape; the story key is the dict key it is stored under."""
        return {
            "run_id": self.run_id,
            "slot": self.slot,
            "pid": self.pid,
            "dispatch_seq": self.dispatch_seq,
            "dispatch_base": self.dispatch_base,
            "state": self.state,
            "detail": self.detail,
            "pause_stage": self.pause_stage,
            "pid_identity": self.pid_identity,
        }

    @classmethod
    def from_dict(cls, key: str, d: Mapping[str, Any]) -> WorkerRecord:
        """Rehydrate a record; an unknown ``state`` reads as ``dead`` (the
        coordinator cannot vouch for it) and malformed numbers as 0/None."""
        raw_state = d.get("state")
        state: WorkerState = (
            cast(WorkerState, raw_state)
            if isinstance(raw_state, str) and raw_state in WORKER_STATES
            else "dead"
        )
        seq = d.get("dispatch_seq")
        ident = d.get("pid_identity")
        return cls(
            story_key=key,
            run_id=str(d.get("run_id", "")),
            slot=_int(d.get("slot")),
            pid=_int(d.get("pid")),
            dispatch_seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
            dispatch_base=str(d.get("dispatch_base", "")),
            state=state,
            detail=str(d.get("detail", "")),
            pause_stage=str(d.get("pause_stage") or ""),
            pid_identity=(
                float(ident)
                if isinstance(ident, int | float) and not isinstance(ident, bool)
                else None
            ),
        )


def _int(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def free_slot(workers: Mapping[str, WorkerRecord], max_parallel: int) -> int | None:
    """The lowest slot of ``1..max_parallel`` no ``running`` record holds, or
    None when every slot is taken."""
    used = {r.slot for r in workers.values() if r.state == "running"}
    return next((s for s in range(1, max_parallel + 1) if s not in used), None)


def pending_integration_keys(
    queue: Sequence[str], cursor: int, recut_pending: Sequence[str] = ()
) -> frozenset[str]:
    """The story keys still waiting to integrate: every queued key (the lane pops
    a key as it retires it, so the queue is exactly the lane's pending set;
    ``cursor`` is the order proof and does not filter) and every re-cut unit
    waiting to be re-dispatched (``recut_pending``). A re-cut unit is still
    pending, so its ``after`` dependents stay held and its epic still counts at
    the epic barrier."""
    del cursor
    return frozenset(queue) | frozenset(recut_pending)


RecutTrigger = Literal["conflict", "verify"]
"""What failed in a unit's integration candidate (``policy.RECUT_TRIGGERS``)."""


@dataclass(frozen=True)
class RecutDecision:
    """Whether a unit whose integration candidate failed is re-cut (thrown away
    and re-dispatched from the current target) or escalated as before, and
    ``why``, operator-facing."""

    action: Literal["recut", "escalate"]
    why: str


def decide_recut(
    trigger: RecutTrigger, *, attempts: int, limit: int, recut_on: frozenset[str]
) -> RecutDecision:
    """Whether a unit whose candidate failed on ``trigger`` is re-cut.

    ``attempts`` is how many times this unit was already re-cut in the run,
    ``limit`` is ``[parallel] recut_attempts`` and ``recut_on`` is
    ``[parallel] recut_on``. It escalates when re-cut is off (``limit`` 0), when
    the unit's re-cuts are spent (``attempts >= limit``), or when ``trigger`` is
    not one ``recut_on`` names. Otherwise it re-cuts."""
    if limit <= 0:
        return RecutDecision("escalate", "re-cut is off ([parallel] recut_attempts = 0)")
    if trigger not in recut_on:
        return RecutDecision(
            "escalate", f"a candidate {trigger} failure is not re-cut ([parallel] recut_on)"
        )
    if attempts >= limit:
        return RecutDecision(
            "escalate",
            f"re-cut {attempts} time(s) already; [parallel] recut_attempts = {limit}",
        )
    return RecutDecision("recut", f"re-cut {attempts + 1} of {limit} after a candidate {trigger}")


def overlap_hold(scope: str, *, latched: frozenset[str], busy: frozenset[str]) -> str | None:
    """:data:`HOLD_OVERLAP_SERIALIZED` when a unit of ``scope`` must wait: the
    scope is latched to serial (``latched``, after a re-cut in it) and another
    unit of it is in flight, queued for integration or re-cut pending
    (``busy``, the scopes of those other units). None otherwise."""
    if scope in latched and scope in busy:
        return HOLD_OVERLAP_SERIALIZED
    return None


def settle_after_lane(
    workers: Mapping[str, WorkerRecord], queue: Sequence[str], cursor: int
) -> dict[str, WorkerRecord]:
    """``workers`` with every built/deferred record the lane has retired marked
    ``integrated``. The lane pops a key as it retires it and raises ``cursor``
    to the retired ``dispatch_seq``, so a record is retired when its key is no
    longer queued and its ``dispatch_seq`` is at or below ``cursor``."""
    queued = frozenset(queue)
    out: dict[str, WorkerRecord] = {}
    for key, record in workers.items():
        seq = record.dispatch_seq
        if record.state in _SETTLED and key not in queued and seq is not None and seq <= cursor:
            record = replace(record, state="integrated")
        out[key] = record
    return out


def coordination_config_ok(*, isolation: str, branch_per: str, merge_strategy: str) -> bool:
    """Whether an ``[scm]`` configuration can run the coordinator at all:
    worktree isolation, one branch per story and a non-ff merge strategy. The
    coordinator's worker units live in worktrees on their own branches and land
    through the dispatch-order lane, which a fast-forward cannot compose."""
    return isolation == "worktree" and branch_per == "story" and merge_strategy != "ff"


def unsettled_parallel_units(
    workers: Mapping[str, Mapping[str, Any]], queue: Sequence[str]
) -> list[str]:
    """The units of a run that dispatched worker runs (``workers``, the persisted
    ``RunState.workers``) that only a coordinator can still land: every queued
    key a worker run built (it holds a worker record, whatever its state), in
    dispatch order, then every other worker record not yet ``integrated``, by
    key. Ownership is per unit: a queued key with no worker record was
    dispatched by the run itself (a sequential run, or one a coordinator handed
    over to the sequential pick loop), so it stays the sequential recovery's to
    finish (a crash between build and integration) — and a run that never
    dispatched a worker has none."""
    queued = [k for k in dict.fromkeys(queue) if k in workers]
    rest = sorted(
        k
        for k, v in workers.items()
        if k not in queued and WorkerRecord.from_dict(k, v).state != "integrated"
    )
    return [*queued, *rest]


def unsettled_parallel_state(
    workers: Mapping[str, Mapping[str, Any]], queue: Sequence[str]
) -> bool:
    """Whether :func:`unsettled_parallel_units` names any unit."""
    return bool(unsettled_parallel_units(workers, queue))


def stranded_parallel_reason(run_id: str, units: Sequence[str]) -> str:
    """Why run ``run_id`` cannot resume: ``units`` (its
    :func:`unsettled_parallel_units`) need a coordinator, and the ``[scm]``
    config no longer allows one (:func:`coordination_config_ok`)."""
    return (
        f"run {run_id}: its parallel units {', '.join(units)} are not landed yet, and "
        'only a coordinator can land them, which needs [scm] isolation = "worktree", '
        'branch_per = "story" and merge_strategy "merge" or "squash"; restore those '
        "to resume it"
    )


def worker_state_from_observation(
    *, outcome_phase: str | None, paused: bool, liveness: str
) -> WorkerState:
    """Classify one observation of a running worker. A live (or unknown) process
    is still ``running``; an exited one is ``built``/``deferred`` by its
    outcome's phase, ``paused`` when its outcome carries a pause, else ``dead``
    (no outcome, or one in a phase the coordinator cannot adopt)."""
    if liveness != "dead":
        return "running"
    if outcome_phase == "built":
        return "built"
    if outcome_phase == "deferred":
        return "deferred"
    if paused:
        return "paused"
    return "dead"


DrainReason = Literal["pause", "usage-limit", "stop", "policy-drift"]
DRAIN_REASONS: Final[frozenset[str]] = frozenset(get_args(DrainReason))

_DRAIN_PRIORITY: Final[Mapping[str, int]] = {
    "pause": 1,
    "usage-limit": 1,
    "policy-drift": 1,
    "stop": 0,
}


@dataclass(frozen=True)
class LanePause:
    """A pause the coordinator's own integration lane raised (a merge-back
    escalation or conflict, a story checkpoint) while a drain stands or workers
    run: its ``stage``, ``reason`` and ``story_key`` verbatim, and its usage-limit
    facts when it is itself a usage-limit pause. Recorded on the drain apart from
    the drain's cause, so neither folds the other away."""

    stage: str
    reason: str
    story_key: str
    reset_at: str | None = None
    limit_class: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "reason": self.reason,
            "story_key": self.story_key,
            "reset_at": self.reset_at,
            "limit_class": self.limit_class,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> LanePause:
        return cls(
            stage=str(d.get("stage") or ""),
            reason=str(d.get("reason") or ""),
            story_key=str(d.get("story_key") or ""),
            reset_at=_opt_str(d.get("reset_at")),
            limit_class=_opt_str(d.get("limit_class")),
        )


@dataclass(frozen=True)
class Drain:
    """A coordinator drain in progress (``RunState.draining``): why it started
    (``reason``) and the unit whose event started it (``trigger_unit``, "" for a
    stop request or a config drift). ``pause_reason`` is the policy-drift cause;
    ``reset_at``/``limit_class`` are a usage-limit cause's facts. ``lane`` is the
    pause the coordinator's own lane step raised (:class:`LanePause`), recorded
    whatever the drain's cause: the lane stays frozen while it stands, and it is
    the pause the drain settles into."""

    reason: DrainReason
    trigger_unit: str
    pause_reason: str = ""
    reset_at: str | None = None
    limit_class: str | None = None
    lane: LanePause | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "trigger_unit": self.trigger_unit,
            "pause_reason": self.pause_reason,
            "reset_at": self.reset_at,
            "limit_class": self.limit_class,
            "lane": self.lane.to_dict() if self.lane is not None else None,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Drain:
        """Rehydrate a persisted drain; an unknown ``reason`` reads as ``pause``
        (the strongest: a drain the coordinator cannot classify must not finish)."""
        raw = d.get("reason")
        reason: DrainReason = (
            cast(DrainReason, raw) if isinstance(raw, str) and raw in DRAIN_REASONS else "pause"
        )
        lane = d.get("lane")
        return cls(
            reason=reason,
            trigger_unit=str(d.get("trigger_unit") or ""),
            pause_reason=str(d.get("pause_reason") or ""),
            reset_at=_opt_str(d.get("reset_at")),
            limit_class=_opt_str(d.get("limit_class")),
            lane=(
                LanePause.from_dict(cast(Mapping[str, Any], lane))
                if isinstance(lane, Mapping)
                else None
            ),
        )


def _opt_str(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def merge_drain(current: Drain | None, incoming: Drain) -> Drain:
    """The drain that stands once ``incoming`` arrives: ``incoming``'s cause wins
    only when its priority is strictly higher (``pause`` == ``usage-limit`` ==
    ``policy-drift`` > ``stop``), so a tie keeps the first cause and its facts —
    the run-wide usage-limit latch, and why a graceful stop never downgrades a
    pause. The lane pause is merged apart from the cause: the first one recorded
    stands (the lane is frozen behind it), whichever drain brought it."""
    if current is None:
        return incoming
    winner = (
        incoming if _DRAIN_PRIORITY[incoming.reason] > _DRAIN_PRIORITY[current.reason] else current
    )
    lane = current.lane or incoming.lane
    return winner if winner.lane == lane else replace(winner, lane=lane)


_BLOCKING: Final[frozenset[str]] = frozenset({"paused", "dead", "stopped", "faulted"})


def _dispatch_order(records: Mapping[str, WorkerRecord]) -> list[WorkerRecord]:
    return sorted(
        records.values(),
        key=lambda r: (r.dispatch_seq is None, r.dispatch_seq or 0, r.story_key),
    )


def _remedy(r: WorkerRecord, parent_run_id: str) -> str:
    """What answers one blocking worker record in a ``worker-drain`` pause.

    A paused worker's remedy follows its own pause stage: an escalation (a
    usage limit included: a session's usage-limit pause escalates) stays in
    its own run (``bmad-loop resolve <run>``; on a usage-limit drain
    ``bmad-loop resolve <parent>`` re-arms every usage-limited one at once, as
    :func:`drain_pause`'s tail says); an approval stage
    (:data:`APPROVAL_STAGES`) is approved only by the operator resuming that
    worker run (``bmad-loop resume <run>``) after reviewing the plan, before the
    parent resume adopts it; any other pause (an environment fault, a story
    gate) is resumed by ``bmad-loop resume <parent>``. A faulted
    one is retried by the parent resume (its detail says what to repair first);
    a dead or stopped one is re-dispatched by it."""
    if r.state == "paused":
        if r.pause_stage == PAUSE_ESCALATION:
            return f"bmad-loop resolve {r.run_id}"
        if r.pause_stage in APPROVAL_STAGES:
            return f"review its plan, then bmad-loop resume {r.run_id} to approve it"
        return f"bmad-loop resume {parent_run_id} resumes it"
    if r.state == "faulted":
        return f"bmad-loop resume {parent_run_id} retries it"
    return f"bmad-loop resume {parent_run_id} re-dispatches it"


def drain_pause(
    drain: Drain,
    workers: Mapping[str, WorkerRecord],
    *,
    parent_run_id: str,
    recut_pending: Sequence[str] = (),
) -> tuple[str, str, str]:
    """``(reason, stage, story_key)`` of the pause a settled ``drain`` raises.

    With no lane pause it pauses at ``worker-drain``: the reason lists every
    paused, dead, stopped or faulted worker run in dispatch order with its remedy
    (`_remedy`) — then the built units still waiting behind them, then the re-cut
    units waiting to be re-dispatched (``recut_pending``, "re-cut, re-dispatches
    on resume") — and ends with ``bmad-loop resume <parent>``. A usage-limit drain's reason starts with
    :data:`~bmad_loop.escalation.USAGE_LIMIT_REASON_PREFIX`, and with no lane
    pause and a usage-limited worker run (:func:`usage_limited_workers`) its tail
    also names the one-gesture remedy, ``bmad-loop resolve <parent>``, which
    re-arms every usage-limited worker run and resumes; a policy drift's leads
    with its cause. ``story_key`` is the trigger unit, else the first
    blocking worker's, else "".

    A lane pause (``drain.lane``) is the pause raised: its stage, key and reason
    verbatim, the reason followed by that worker-drain wording (``; also: ...``)
    whenever a worker run blocks, a re-cut unit waits or a policy drift stands,
    so neither cause hides the other."""
    ordered = _dispatch_order(workers)
    blocking = [r for r in ordered if r.state in _BLOCKING]
    parts: list[str] = []
    for r in blocking:
        what = f"worker run {r.run_id} for {r.story_key}"
        detail = f": {r.detail}" if r.detail else ""
        verb = {"paused": "paused", "faulted": "faulted", "dead": "died"}.get(
            r.state, "was stopped"
        )
        parts.append(f"{what} {verb}{detail} — {_remedy(r, parent_run_id)}")
    waiting = [r.story_key for r in ordered if r.state in _SETTLED]
    if waiting:
        parts.append("built and waiting behind them: " + ", ".join(waiting))
    if recut_pending:
        parts.append("re-cut, re-dispatches on resume: " + ", ".join(recut_pending))
    lead = ""
    if drain.reason == "usage-limit":
        lead = USAGE_LIMIT_REASON_PREFIX
    elif drain.reason == "policy-drift" and drain.pause_reason:
        lead = f"{drain.pause_reason}; "
    if drain.reason == "policy-drift":
        tail = f"restore them, then bmad-loop resume {parent_run_id}"
    else:
        tail = f"then bmad-loop resume {parent_run_id}"
    if is_usage_limit_drain(drain) and usage_limited_workers(workers):
        tail += (
            f", or bmad-loop resolve {parent_run_id} to re-arm every usage-limited "
            "worker run and resume"
        )
    body = "; ".join(parts) if parts else "worker runs drained"
    worker_reason = f"{lead}{body}; {tail}"
    lane = drain.lane
    if lane is not None:
        if blocking or recut_pending or drain.reason == "policy-drift":
            return f"{lane.reason}; also: {worker_reason}", lane.stage, lane.story_key
        return lane.reason, lane.stage, lane.story_key
    key = drain.trigger_unit or (blocking[0].story_key if blocking else "")
    return worker_reason, PAUSE_WORKER_DRAIN, key


def is_usage_limit_drain(drain: Drain) -> bool:
    """Whether ``drain`` is the run-wide usage-limit drain with no lane pause:
    the one ``worker-drain`` pause ``bmad-loop resolve <parent>`` answers by
    re-arming every usage-limited worker run (:func:`usage_limited_workers`).
    A lane pause is the pause raised (:func:`drain_pause`), so it keeps its own
    remedy."""
    return drain.reason == "usage-limit" and drain.lane is None


def usage_limit_drain(raw_draining: Mapping[str, Any] | None) -> bool:
    """:func:`is_usage_limit_drain` over a persisted ``RunState.draining``
    (rehydrated by :meth:`Drain.from_dict`); None — no drain — is not one."""
    return raw_draining is not None and is_usage_limit_drain(Drain.from_dict(raw_draining))


def is_usage_limited(r: WorkerRecord) -> bool:
    """Whether ``r`` is a worker run paused by a usage limit: ``paused`` at the
    escalation stage with a detail starting with
    :data:`~bmad_loop.escalation.USAGE_LIMIT_REASON_PREFIX` — the classification
    the coordinator's poll and re-adoption start a usage-limit drain on."""
    return (
        r.state == "paused"
        and r.pause_stage == PAUSE_ESCALATION
        and r.detail.startswith(USAGE_LIMIT_REASON_PREFIX)
    )


def usage_limited_workers(workers: Mapping[str, WorkerRecord]) -> list[WorkerRecord]:
    """The usage-limited worker runs (:func:`is_usage_limited`) in dispatch
    order: what ``bmad-loop resolve <parent>`` re-arms on a usage-limit drain."""
    return [r for r in _dispatch_order(workers) if is_usage_limited(r)]


def drain_usage_facts(drain: Drain) -> tuple[str | None, str | None] | None:
    """The usage-limit facts ``(reset_at, limit_class)`` the pause a settled
    ``drain`` raises carries, or None when it carries none.

    A lane pause decides alone, since it is the pause raised: its own facts when
    it is itself a usage-limit pause, else none — an escalation or a checkpoint
    waits on a human, and facts on it would let ``resolve --at-reset`` resume
    straight over it (the usage-limited worker run keeps its own facts, and the
    reason names it). With no lane pause, a usage-limit drain (or one that
    recorded facts) carries them."""
    lane = drain.lane
    if lane is not None:
        if lane.reset_at or lane.limit_class:
            return lane.reset_at, lane.limit_class
        return None
    if drain.reason == "usage-limit" or drain.reset_at or drain.limit_class:
        return drain.reset_at, drain.limit_class
    return None
