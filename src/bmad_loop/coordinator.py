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
it. ``stopped`` is a worker the coordinator stopped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast, get_args

WorkerState = Literal["running", "built", "deferred", "paused", "dead", "stopped", "integrated"]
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
"""A worker run paused or died: nothing new is admitted."""
HOLD_MAX_STORIES: Final = "max-stories"
"""The run's ``--max-stories`` cap is reached."""
HOLD_POLICY_DRIFT: Final = "policy-drift"
"""The coordinator's config digest no longer matches the run's trusted digest:
a new worker would refuse it."""

_SETTLED: Final[frozenset[str]] = frozenset({"built", "deferred"})


@dataclass(frozen=True)
class WorkerRecord:
    """One worker run as the coordinator tracks it. ``pid`` is 0 until the
    process is spawned; ``detail`` is operator-facing free text kept in state
    only (a pause reason, or why the worker ended without an outcome)."""

    story_key: str
    run_id: str
    slot: int
    pid: int
    dispatch_seq: int | None
    dispatch_base: str
    state: WorkerState
    detail: str = ""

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
        return cls(
            story_key=key,
            run_id=str(d.get("run_id", "")),
            slot=_int(d.get("slot")),
            pid=_int(d.get("pid")),
            dispatch_seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
            dispatch_base=str(d.get("dispatch_base", "")),
            state=state,
            detail=str(d.get("detail", "")),
        )


def _int(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def free_slot(workers: Mapping[str, WorkerRecord], max_parallel: int) -> int | None:
    """The lowest slot of ``1..max_parallel`` no ``running`` record holds, or
    None when every slot is taken."""
    used = {r.slot for r in workers.values() if r.state == "running"}
    return next((s for s in range(1, max_parallel + 1) if s not in used), None)


def pending_integration_keys(queue: Sequence[str], cursor: int) -> frozenset[str]:
    """The story keys still waiting in the integration lane: every queued key
    (the lane pops a key as it retires it, so the queue is exactly the pending
    set; ``cursor`` is the order proof and does not filter)."""
    del cursor
    return frozenset(queue)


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
