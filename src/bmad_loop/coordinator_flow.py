"""The parallel worker coordinator shared by the engines that fan units out to
worker runs.

:class:`CoordinatorFlowMixin` holds the coordinator's generic machinery: the
coordinator tick (:meth:`CoordinatorFlowMixin._coordinate`), drains and their
settlement, the resume's re-adoption of worker runs, the poll that adopts a
finished worker's unit, the integration-lane drain, and worker dispatch and
spawn. A coordinator reads only a worker's published outcome, its run state and
its liveness; it never writes a worker's ``state.json``, and a worker never
integrates: the coordinator lands each adopted unit through its own lane, in
dispatch order.

Admission belongs to the subclass, behind a small seam:

* :meth:`CoordinatorFlowMixin._admit` — one admission round (abstract).
* :meth:`CoordinatorFlowMixin._dispatch_placeholder` — the PENDING task a
  dispatched unit registers under its key.
* :meth:`CoordinatorFlowMixin._coordination_eligible` — whether this engine's
  run may coordinate at all, ANDed into
  :attr:`CoordinatorFlowMixin._coordinating`.

An engine composes it ahead of :class:`~bmad_loop.checkpoints.CheckpointFlowMixin`
(``class TicketsEngine(CoordinatorFlowMixin, CheckpointFlowMixin, Engine)``): the
checkpoint mixin's ``_graceful_stop_pending`` does not call ``super()``, so the
coordinator's override must come first in the MRO to be the one that runs.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NoReturn, cast

from . import (
    deferredwork,
    envvars,
    gates,
    runs,
    verify,
    workerrun,
)
from .coordinator import (
    APPROVAL_STAGES,
    HOLD_DRAINING,
    HOLD_OVERLAP_SERIALIZED,
    HOLD_POLICY_DRIFT,
    Drain,
    LanePause,
    RecutTrigger,
    WorkerRecord,
    coordination_config_ok,
    decide_recut,
    drain_pause,
    drain_usage_facts,
    free_slot,
    merge_drain,
    overlap_hold,
    settle_after_lane,
    stranded_parallel_reason,
    unsettled_parallel_units,
    worker_state_from_observation,
)
from .coordinator_io import (
    ProcessWorkerSpawner,
    WorkerAdoptionError,
    WorkerHandle,
    WorkerSpawner,
    WorkerSpawnRequest,
    adopt_worker_unit,
    composed_worker_engine,
    fence_worker_launch,
    republish_worker_outcome,
    stop_worker_runs,
    worker_liveness,
    worker_log_path,
)
from .engine import RunPaused, RunStopped
from .escalation import (
    USAGE_LIMIT_REASON_PREFIX,
    UsageLimitPause,
    resume_skipped_escalation_keys,
)
from .journal import load_state
from .model import (
    PAUSE_ESCALATION,
    PAUSE_STORY_GATE,
    PAUSE_WORKER_DRAIN,
    Phase,
    RunState,
    StoryTask,
)
from .statemachine import advance
from .workspace import (
    candidate_worktree_path,
    discard_candidate_worktree,
    discard_worktree,
    orphan_preserve_ref_name,
)
from .worktree_flow import UnitRecut

if TYPE_CHECKING:
    from .engine import Engine

    _MixinBase = Engine
else:
    _MixinBase = object


COORDINATOR_TICK_S: Final = 2.0
"""Seconds a parallel coordinator sleeps between ticks (`CoordinatorFlowMixin._coordinate`)."""

_POLICY_DRIFT_REASON: Final = "policy or profiles changed mid-run (config digest mismatch)"
_GRANTS_DRIFT_REASON: Final = "plugin grants changed mid-run (grant digest mismatch)"


def _live_config_digest(project: Path) -> str:
    from .runsetup import live_config_digest

    return live_config_digest(project)


def _live_grants_digest(project: Path) -> str:
    """The grant store as a worker launched now would read it, digested."""
    from .plugins.grants import grants_digest
    from .plugins.store import load_grants

    return grants_digest(load_grants(project))


def _unreadable_outcome_detail(error: Exception) -> str:
    """A faulted worker's detail for an outcome file it cannot read. Every resume
    re-reads the same file, so the detail names the repair: once the file is gone
    the parent's resume treats the worker as one that never published, republishing
    the outcome from a finished BUILT/DEFERRED state (`republish_worker_outcome`)
    or resuming it (`_readopt_workers`)."""
    return (
        f"unreadable worker-outcome.json ({error}); delete that file and the parent's "
        "resume republishes it from the worker's finished state or resumes the worker"
    )


def _approval_spec_hint(worker_state: RunState, key: str) -> str:
    """`` (spec <path>)``: where the worker run paused at an approval stage keeps
    the spec to review (in its own worktree, resolved on its own mount), or ""
    when its task records none. A path that cannot be resolved says so instead:
    the hint only points the operator at what to review."""
    task = worker_state.tasks.get(key)
    if task is None or not task.spec_file:
        return ""
    try:
        return f" (spec {runs.task_spec_path(task, worker_state)})"
    except (OSError, ValueError) as e:
        return f" (its spec path cannot be resolved: {e})"


def _str_or_none(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


class CoordinatorFlowMixin(_MixinBase):
    def _init_coordinator(
        self,
        *,
        worker_spawner: WorkerSpawner | None,
        coordinator_sleep: Callable[[float], None],
        digest_probe: Callable[[], str] | None,
        grants_probe: Callable[[], str] | None,
    ) -> None:
        """Set up the coordinator's state; the engine calls it after the base
        ``Engine.__init__`` (the probes read ``self.paths``)."""
        # Parallel coordinator only (`_coordinating`): the worker-run seam, the
        # tick sleep, and the config-drift probe (a fresh digest of the on-disk
        # config, compared with the run's trusted one before each admission).
        self._worker_spawner: WorkerSpawner = worker_spawner or ProcessWorkerSpawner()
        self._coordinator_sleep = coordinator_sleep
        self._digest_probe: Callable[[], str] = digest_probe or (
            lambda: _live_config_digest(self.paths.project)
        )
        # ...and the plugin grant store's digest, compared with the set this run
        # stamped at launch or resume (`runs.read_trusted_grants_digest`).
        self._grants_probe: Callable[[], str] = grants_probe or (
            lambda: _live_grants_digest(self.paths.project)
        )
        # story key -> handle of a worker this process started (in memory only).
        self._worker_handles: dict[str, WorkerHandle] = {}
        # (ticket, hold reason[, holders]) already journaled as `admission-held`.
        self._admission_noted: set[tuple[str, ...]] = set()
        # Set only while `_step_lane` drains the lane: the one place a candidate
        # conflict may re-cut its unit (`_recut_requested`).
        self._lane_recut_armed = False
        # Latched once the config digest drifted: nothing more is admitted.
        self._policy_drifted = False
        # What drifted, once `_policy_drifted` latched: the drain's pause reason.
        self._drift_reason = _POLICY_DRIFT_REASON
        # Set once `_resume_coordination` cleared any drain an earlier process
        # left: from then on `state.draining` is this process' own.
        self._coordination_resumed = False

    # ------------------------------------------------------------------ seam

    def _coordination_eligible(self) -> bool:
        """Whether this engine's run may coordinate worker runs at all, beyond the
        ``[scm]`` config and run kind :attr:`_coordinating` checks."""
        raise NotImplementedError

    def _admit(self) -> bool:
        """One admission round; True when the run has nothing left to do."""
        raise NotImplementedError

    def _dispatch_placeholder(self, key: str) -> StoryTask:
        """The PENDING task ``key`` registers as when it is dispatched to a
        worker run, before its dispatch base and order are stamped."""
        raise NotImplementedError

    def _recut_scope(self, task: StoryTask) -> str:
        """The scope a re-cut of ``task`` latches to serial
        (`RunState.overlap_latched`): once latched, a unit of that scope waits
        while another unit of it is pending (`overlap_hold`). Base: the unit
        itself."""
        return task.story_key

    def _recut_walk_back(self, task: StoryTask) -> None:
        """Walk the work source's record of ``task`` back for its re-dispatch,
        once its worker run has exited (`_recut_unit`). Base: none."""
        del task

    # ----------------------------------------------------------- coordinator

    @property
    def _coordinating(self) -> bool:
        """Whether this run coordinates worker runs: ``max_parallel > 1``, or
        parallel units a resume found not landed yet (`_settling`), under
        worktree isolation, one branch per story and a non-ff merge
        (`coordination_config_ok`), in a run that is not a worker or a replay (a
        chained initiative child run coordinates its own child's tickets), when
        the engine allows it (`_coordination_eligible`). Otherwise `_loop` is the
        sequential base loop."""
        scm = self.policy.scm
        return (
            (scm.max_parallel > 1 or self._settling)
            and coordination_config_ok(
                isolation=scm.isolation,
                branch_per=scm.branch_per,
                merge_strategy=scm.merge_strategy,
            )
            and self.state.worker_of is None
            and not self.state.replay_of
            and self._coordination_eligible()
        )

    @property
    def _settling(self) -> bool:
        """``max_parallel`` is 1 now, but the run still holds parallel units
        (`unsettled_parallel_units`: a worker record not integrated, or a
        queued unit a worker run built) that only the coordinator can land: an
        operator lowered max_parallel before resuming a stopped or drained
        parallel run. The coordinator then adopts, settles and lands them in
        dispatch order and admits nothing new; once nothing is pending the
        sequential pick loop takes over (`_loop`)."""
        return self.policy.scm.max_parallel <= 1 and bool(self._unsettled_units())

    def _unsettled_units(self) -> list[str]:
        return unsettled_parallel_units(self.state.workers, self.state.integration_queue)

    def _refuse_stranded_units(self) -> None:
        """Pause instead of running sequentially over parallel units only a
        coordinator can land, when the ``[scm]`` config no longer allows one
        (`stranded_parallel_reason`). The resume and resolve refusals catch this
        before any write; this is the engine's own backstop."""
        if self.state.worker_of is not None or self.state.replay_of:
            return
        units = self._unsettled_units()
        if units:
            raise RunPaused(
                stranded_parallel_reason(self.state.run_id, units),
                PAUSE_WORKER_DRAIN,
                units[0],
            )

    def _clear_stale_drain(self) -> None:
        """Clear a drain persisted by an earlier coordinator whose units have all
        landed since (`drain-cleared`), so a sequential resume carries no
        leftover ``draining`` into status. A no-op for a run that never drained."""
        raw = self.state.draining
        if raw is not None:
            self.journal.append("drain-cleared", reason=Drain.from_dict(raw).reason)
            self.state.draining = None
            self._save()

    def _inflight_owned_elsewhere(self, task: StoryTask) -> bool:
        """A coordinator's placeholder for a unit a worker run still holds
        (running, paused, dead, stopped or faulted) is that worker's to finish,
        never `_finish_inflight`'s; a ``recut`` one is `_redispatch_recut`'s."""
        record = self.state.workers.get(task.story_key)
        return record is not None and record.get("state") not in (
            "built",
            "deferred",
            "integrated",
        )

    def _worker_records(self) -> dict[str, WorkerRecord]:
        return {k: WorkerRecord.from_dict(k, v) for k, v in self.state.workers.items()}

    def _put_worker(self, record: WorkerRecord) -> None:
        self.state.workers[record.story_key] = record.to_dict()

    def _coordinate(self) -> bool:
        """The parallel coordinator's loop; returns True when the sequential pick
        loop is to take over (`_settling`: the leftover units all landed), False
        when the run is over. It first answers a resume
        (`_resume_coordination`: a stale drain is cleared, each worker run
        re-adopted or re-dispatched). Then each tick, in order: honor a stop
        request (a graceful one with work pending becomes a ``stop`` drain); poll
        the running worker runs, adopting each BUILT or DEFERRED unit whose worker
        exited (a paused, dead or faulted one starts a drain); drain the
        integration lane in dispatch order (`_after_story` for each unit it
        retires, before the next head integrates; a pause it raises while
        workers run or a drain stands is recorded on the drain as its lane
        pause); then settle a standing drain or admit.

        Admission has two paths. With nothing pending (no worker running, the
        lane empty) it is the sequential pick, epic-boundary gate and run end
        included, and the picked ticket goes to a worker. With units pending
        and a slot free it admits the ready set
        (:meth:`TicketsWorkSource.ready`): no ticket behind a pending
        prerequisite and none of another epic, so epic boundaries, the run-end
        retrospective and a pick-time pause are all met at zero in flight.

        A drain (``state.draining``, :class:`~bmad_loop.coordinator.Drain`)
        admits nothing. Once no worker runs and the lane made no progress in a
        tick, a ``stop`` drain stops the run gracefully and any other pauses it
        once (:func:`~bmad_loop.coordinator.drain_pause`): at ``worker-drain``
        naming each worker run and its remedy, or with the lane's own pause
        re-raised (any blocking worker run still named in its reason). A
        config-digest drift is the ``policy-drift`` drain.

        While `_settling` (``max_parallel`` is 1 and the run resumed with
        parallel units not landed) nothing is admitted: running workers are
        polled and adopted and the lane lands their units in dispatch order;
        once nothing is pending, it returns True."""
        self._resume_coordination()
        while True:
            self._check_stop_while_coordinating()
            self._poll_workers()
            progressed = self._step_lane()
            records = self._worker_records()
            running = self.state.in_flight_keys()
            drain = self._drain()
            if drain is None and (
                self._policy_drifted or (self._admission_wanted(records) and self._config_drifted())
            ):
                self._start_policy_drift_drain()
                drain = self._drain()
            if drain is not None:
                self._note_hold(drain.trigger_unit, HOLD_DRAINING)
                if not running and not progressed:
                    self._settle_drain(drain)
            else:
                # A re-cut unit goes first, ahead of any new admission, and never
                # through its max_stories gates (`_redispatch_recut`).
                self._redispatch_recut()
                if self.policy.scm.max_parallel <= 1:
                    if not self._pending_work():
                        return True
                elif self._admit():
                    return False
            self._coordinator_sleep(COORDINATOR_TICK_S)

    # -------------------------------------------------------- drain / resume

    def _start_policy_drift_drain(self) -> None:
        """Hold admission on a config-digest drift (`admission-held`,
        ``policy-drift``) and record the ``policy-drift`` drain."""
        self._note_hold("", HOLD_POLICY_DRIFT)
        self._start_drain(Drain("policy-drift", "", pause_reason=self._drift_reason))

    def _drain(self) -> Drain | None:
        raw = self.state.draining
        return Drain.from_dict(raw) if raw is not None else None

    def _start_drain(self, incoming: Drain) -> None:
        """Merge ``incoming`` into the standing drain (`merge_drain`), persisting
        it only when the stored drain changed: `drain-started` when its cause
        changed, `drain-lane-paused` when a lane pause was first recorded."""
        current = self._drain()
        merged = merge_drain(current, incoming)
        if merged == current:
            return
        self.state.draining = merged.to_dict()
        self._save()
        if current is None or (merged.reason, merged.trigger_unit) != (
            current.reason,
            current.trigger_unit,
        ):
            self.journal.append(
                "drain-started", reason=merged.reason, story_key=merged.trigger_unit or None
            )
        lane = merged.lane
        if lane is not None and (current is None or current.lane is None):
            self.journal.append(
                "drain-lane-paused", stage=lane.stage, story_key=lane.story_key or None
            )

    def _graceful_stop_pending(self) -> bool:
        """A graceful stop is also pending when the coordinator already consumed
        the request into a ``stop`` drain (`_check_stop_while_coordinating`): a
        unit the lane lands under it skips its done_checkpoint, as a sequential
        run's last story before a graceful stop does. A stored ``stop`` drain
        means no pause stands (`merge_drain` keeps a pause above a stop). Only
        a drain this process recorded counts: one an earlier process left is
        stale until `_resume_coordination` clears it, and a unit the resume's
        replay pass or `_finish_inflight` lands before that keeps its
        checkpoint.

        Under a standing drain of any other cause, no stop is pending, even with
        a request lodged since the tick-head check: `_check_stop_while_coordinating`
        only notes it (`drain-stop-noted`) and the run pauses as the drain
        settles, so the unit keeps its done_checkpoint."""
        drain = self._drain() if self._coordination_resumed else None
        if drain is not None:
            return drain.reason == "stop"
        # the checkpoint mixin's when it is next in the MRO (`TicketsEngine`),
        # else the base engine's request-file check (`SweepEngine`)
        return super()._graceful_stop_pending()

    def _pending_work(self) -> bool:
        return bool(
            self.state.in_flight_keys() or self.state.integration_queue or self.state.recut_pending
        )

    def _check_stop_while_coordinating(self) -> None:
        """`_check_stop_request`, with a graceful stop that finds work pending
        turned into a ``stop`` drain (running workers finish and integrate, then
        the run stops). Under a standing pause drain the stop is only journaled
        (`drain-stop-noted`) whether or not work is still pending: the run still
        pauses, as the drain settles. A hard stop propagates."""
        try:
            self._check_stop_request()
        except RunStopped as stop:
            if not stop.graceful:
                raise
            current = self._drain()
            if current is not None and current.reason != "stop":
                self.journal.append("drain-stop-noted", reason=current.reason)
                return
            if not self._pending_work():
                raise
            self._start_drain(Drain("stop", ""))

    def _step_lane(self) -> bool:
        """`_drain_lane`, unless a pause the lane raised already stands (the lane
        stays frozen until the resume, as a sequential run's would), whatever
        drain recorded it. A `RunPaused` out of the lane is recorded on the drain
        as its lane pause (:class:`~bmad_loop.coordinator.LanePause`, starting a
        ``pause`` drain when none stands), and the drain re-raises it once the
        workers settle; only with no drain standing and no worker running does
        it propagate at once, as a sequential run's would.

        A `UnitRecut` out of the lane (a candidate conflict ``[parallel]
        recut_attempts`` allows re-cutting, `_recut_requested`) is no pause: the
        lane did not pop the unit, and `_recut_unit` takes it out of the lane for
        re-dispatch. A `RunPaused` out of `_recut_unit` itself (a walk-back or
        reopen that refused) is a lane pause like any other, so running workers
        are drained before the run pauses. ``_lane_recut_armed`` is set only for
        this drain, so a merge the resume's replay pass runs itself escalates;
        the queued units it leaves to the lane (`_replay_defers_to_lane`) re-cut
        here."""
        drain = self._drain()
        if drain is not None and drain.lane is not None:
            return False
        self._lane_recut_armed = True
        try:
            try:
                return self._drain_lane()
            except UnitRecut as sig:
                # Raised inside the integration lock and out of it by now: the
                # re-cut's writes never run under `integration_guard`.
                self._lane_recut_armed = False
                self._recut_unit(sig)
                return True
        except RunPaused as p:
            if self._drain() is None and not self.state.in_flight_keys():
                raise
            usage = p.usage_limit
            key = p.story_key or ""
            self._start_drain(
                Drain(
                    "pause",
                    key,
                    lane=LanePause(
                        p.stage,
                        p.reason,
                        key,
                        reset_at=usage.reset_at if usage is not None else None,
                        limit_class=usage.limit_class if usage is not None else None,
                    ),
                )
            )
            return False
        finally:
            self._lane_recut_armed = False

    def _settle_drain(self, drain: Drain) -> NoReturn:
        """End a drain that has nothing left to wait for: a ``stop`` with no lane
        pause stops the run gracefully; anything else pauses once
        (`drain_pause`: a lane pause leads, any blocking worker run still named),
        carrying usage-limit facts only when that pause is itself a usage-limit
        one (`drain_usage_facts`)."""
        self._save()
        if drain.reason == "stop" and drain.lane is None:
            raise RunStopped(graceful=True)
        reason, stage, key = drain_pause(
            drain,
            self._worker_records(),
            parent_run_id=self.state.run_id,
            recut_pending=self.state.recut_pending,
        )
        pause = RunPaused(reason, stage, key or None)
        facts = drain_usage_facts(drain)
        if facts is not None:
            pause.usage_limit = UsageLimitPause(*facts)
        raise pause

    def _resume_coordination(self) -> None:
        """Answer a resume before the first tick: a persisted drain is cleared
        (`drain-cleared`; the resume is the operator's answer to it), then every
        worker run not yet built, deferred or integrated is re-adopted in
        dispatch order (`_readopt_workers`). Once per process: a later call is a
        no-op."""
        if self._coordination_resumed:
            return
        self._clear_stale_drain()
        self._coordination_resumed = True
        self._readopt_workers()

    def _readopt_workers(self) -> None:
        """Re-adopt each unfinished worker run of a resumed coordinator, in
        dispatch order, from its liveness, its run dir and its own state (a
        ``recut`` record has no worker process and is skipped: `_redispatch_recut`
        dispatches its unit afresh):

        * alive, or ``unknown`` (incl. a pid file not yet naming the recorded
          pid while that pid is alive, `_worker_liveness`) → ``running``
          (`worker-readopted`); never re-dispatched, so a worker is never driven
          twice. A record with no pid whose run is composed but read dead is
          re-read once the composer's publication under the worker's state lock
          is done (`composed_worker_engine`): a pid file then naming a process
          that is not dead readopts that process, its pid and identity recorded,
          never a ``resume`` that would only refuse and leave the record
          following its exit; a pid file that cannot be re-read is ``faulted``
          plus a pause drain;
        * dead with a BUILT/DEFERRED outcome → ``running``, so the first poll
          adopts it as for any exited worker;
        * dead with no outcome, or a stale one (not BUILT/DEFERRED: a pause the
          operator's ``bmad-loop resume <worker>`` answered), but a finished
          BUILT/DEFERRED run state (it died before publishing, or the write
          faulted) → its outcome republished from that state
          (`republish_worker_outcome`, ``worker-outcome-republished``), then
          ``running`` as above: a finished run refuses ``resume``. An
          unfinished run's outcome is never replaced, so an approval pause it
          still holds reads paused below;
        * dead and never composed as a run (no ``state.json``) → a fresh spawn
          under a new run id in the same slot, dispatch order and base
          (`worker-redispatched`, ``fresh``). A record with no pid (its launch
          interrupted before the pid was saved, so nothing proves that launch
          gone) first has its run id fenced (`_fence_unrecorded_launch`); a run
          dir that launch already claimed is unresolved → ``faulted`` plus a
          pause drain, never a second worker;
        * dead with an unreadable outcome or run state → ``faulted`` plus a
          pause drain (`_fault_worker`), and the next worker is still re-adopted;
          the next resume retries it;
        * dead with its story still escalated → ``paused`` plus a pause drain:
          only ``bmad-loop resolve <worker>`` re-arms it;
        * dead and paused at an approval stage (`APPROVAL_STAGES`: a plan
          checkpoint, an owed plan review, a spec approval) → ``paused`` plus a
          pause drain, never resumed here: resuming it is the approval, which
          only the operator's own ``bmad-loop resume <worker>`` gives — so a hard
          stop or crash that left the record unsettled never approves it
          silently. Once the operator resumed it, it reads alive or built above;
        * dead otherwise (paused short of an escalation or an approval, stopped,
          crashed) → ``bmad-loop resume <worker>`` (`worker-redispatched`,
          ``resume``).

        A ``faulted`` record (an earlier coordinator could not take its outcome)
        is retried the same way: a BUILT/DEFERRED outcome goes back to
        ``running`` and the first poll adopts it again."""
        for key in self._unsettled_worker_keys():
            record = WorkerRecord.from_dict(key, self.state.workers[key])
            if record.state == "recut":
                continue  # no process: `_redispatch_recut` dispatches it afresh
            run_dir = runs.run_dir_for(self.paths.project, record.run_id)
            liveness = self._worker_liveness(record, run_dir)
            if liveness == "dead" and not record.pid and runs.is_run(run_dir):
                try:
                    liveness, pid, identity = composed_worker_engine(run_dir)
                except RunStopped:
                    raise  # a hard stop landing mid-read is a stop, never this worker's fault
                except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                    self._fault_worker(
                        record, f"its run's engine pid cannot be re-read ({e}); inspect it"
                    )
                    continue
                if pid is not None and liveness != "dead":
                    record = replace(record, pid=pid, pid_identity=identity)
            if liveness != "dead":
                self._put_worker(replace(record, state="running"))
                self._save()
                self.journal.append(
                    "worker-readopted", story_key=key, run_id=record.run_id, liveness=liveness
                )
                continue
            if not runs.is_run(run_dir):
                if not record.pid and not self._fence_unrecorded_launch(record, run_dir):
                    continue
                self._redispatch_fresh(record)
                continue
            try:
                outcome = workerrun.read_worker_outcome(run_dir)
            except workerrun.WorkerOutcomeError as e:
                self._fault_worker(record, _unreadable_outcome_detail(e))
                continue
            phase = outcome.get("phase") if outcome is not None else None
            if phase in ("built", "deferred"):
                self._put_worker(replace(record, state="running"))
                self._save()
                continue
            try:
                worker_state = load_state(run_dir)
            except RunStopped:
                raise  # a hard stop landing mid-read is a stop, never this worker's fault
            except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                self._fault_worker(record, f"its run state cannot be read ({e}); inspect it")
                continue
            if worker_state.finished:
                try:
                    republished = republish_worker_outcome(
                        run_dir, parent_run_id=self.state.run_id, story_key=key
                    )
                except RunStopped:
                    raise  # a hard stop landing mid-republish is a stop, never this worker's fault
                except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                    self._fault_worker(
                        record, f"its finished state's outcome cannot be republished ({e})"
                    )
                    continue
                if republished is not None:
                    self._put_worker(replace(record, state="running"))
                    self._save()
                    self.journal.append(
                        "worker-outcome-republished",
                        story_key=key,
                        run_id=record.run_id,
                        phase=republished,
                    )
                    continue
            if resume_skipped_escalation_keys(worker_state):
                reason = worker_state.paused_reason or "escalated"
                self._put_worker(
                    replace(record, state="paused", detail=reason, pause_stage=PAUSE_ESCALATION)
                )
                self._save()
                self._start_drain(
                    Drain(
                        "usage-limit" if reason.startswith(USAGE_LIMIT_REASON_PREFIX) else "pause",
                        key,
                        reset_at=worker_state.paused_reset_at,
                        limit_class=worker_state.paused_limit_class,
                    )
                )
                continue
            stage = worker_state.paused_stage or ""
            if stage in APPROVAL_STAGES:
                detail = (worker_state.paused_reason or stage) + _approval_spec_hint(
                    worker_state, key
                )
                self._put_worker(replace(record, state="paused", detail=detail, pause_stage=stage))
                self._save()
                self._start_drain(Drain("pause", key))
                continue
            handle = self._worker_spawner.resume(
                self.paths.project,
                record.run_id,
                worker_log_path(self.run_dir, key),
                slot=record.slot,
                slots=self._worker_slots(),
            )
            self._worker_handles[key] = handle
            self._put_worker(
                replace(
                    record,
                    state="running",
                    pid=handle.pid,
                    pid_identity=handle.identity,
                    detail="",
                    pause_stage="",
                )
            )
            self._save()
            self.journal.append(
                "worker-redispatched", story_key=key, run_id=record.run_id, mode="resume"
            )

    def _worker_liveness(self, record: WorkerRecord, run_dir: Path) -> str:
        """``record``'s liveness (`coordinator_io.worker_liveness`): the
        spawner's read, except that a worker this process holds no launch handle
        for reads ``unknown``, not ``dead``, while its run's pid file does not
        name its recorded pid and that pid still names the launched process —
        a re-adopted worker still composing, or relaunched over its previous
        engine's stale pid file. Shared by `_readopt_workers` and
        `_poll_workers`, so the first poll after a resume never reads dead what
        the re-adoption just read unknown."""
        handle = self._worker_handles.get(record.story_key)
        return worker_liveness(
            self._worker_spawner.liveness(run_dir, handle),
            run_dir,
            pid=record.pid,
            identity=record.pid_identity,
            handle=handle,
        )

    def _unsettled_worker_keys(self) -> list[str]:
        """Worker record keys not built, deferred or integrated, in dispatch order."""
        records = [
            r
            for r in self._worker_records().values()
            if r.state not in ("built", "deferred", "integrated")
        ]
        records.sort(key=lambda r: (r.dispatch_seq is None, r.dispatch_seq or 0, r.story_key))
        return [r.story_key for r in records]

    def _fence_unrecorded_launch(self, record: WorkerRecord, run_dir: Path) -> bool:
        """Whether ``record``'s launch, interrupted before its pid was saved, is
        ruled out: its run id is fenced (`fence_worker_launch`), so a launch still
        starting can never compose it. Otherwise that launch claimed the run dir
        and may still be composing it (or died mid-composition), or the fence
        cannot be written: the record is ``faulted`` with a pause drain
        (`_fault_worker`), and the next resume asks again."""
        try:
            if fence_worker_launch(run_dir):
                return True
            detail = (
                f"its launch was interrupted before its pid was recorded, and that launch "
                f"claimed worker run {record.run_id} without composing it, so it may still "
                f"be starting; resume again once it has composed, or remove {run_dir} if no "
                "worker process runs"
            )
        except OSError as e:
            detail = (
                f"its launch was interrupted before its pid was recorded, and worker run "
                f"{record.run_id} cannot be fenced against it ({e}); inspect it"
            )
        self._fault_worker(record, detail)
        return False

    def _redispatch_fresh(self, record: WorkerRecord) -> None:
        """Spawn a worker whose run was never composed again, under a new run id
        in the record's slot, dispatch order and base."""
        fresh = replace(
            record,
            run_id=self._new_worker_run_id(),
            pid=0,
            pid_identity=None,
            state="running",
            detail="",
            pause_stage="",
        )
        self._put_worker(fresh)
        self._save()
        self._spawn_worker(fresh)
        self.journal.append(
            "worker-redispatched", story_key=fresh.story_key, run_id=fresh.run_id, mode="fresh"
        )

    @staticmethod
    def _worker_spec_hint(run_dir: Path, key: str) -> str:
        """`_approval_spec_hint` from the worker run's own state; a state that
        cannot be read says so in the hint (it only names a path to review)."""
        try:
            return _approval_spec_hint(load_state(run_dir), key)
        except RunStopped:
            raise  # a hard stop landing mid-read is a stop, never an unreadable spec
        except Exception as e:  # noqa: BLE001 — named in the pause reason, visibly
            return f" (its spec path cannot be read: {e})"

    def _fault_worker(self, record: WorkerRecord, detail: str) -> None:
        """Record an exited worker run whose outcome the coordinator cannot take
        (an unreadable ``worker-outcome.json`` or run state, a refused adoption)
        as ``faulted`` with ``detail`` (`worker-faulted`), and start a pause
        drain: its siblings keep being polled and adopted, the drain settles
        into a ``worker-drain`` pause naming it (`drain_pause`), and the resume
        retries it (`_readopt_workers`)."""
        self._put_worker(replace(record, state="faulted", detail=detail, pause_stage=""))
        self._worker_handles.pop(record.story_key, None)
        self.journal.append(
            "worker-faulted", story_key=record.story_key, run_id=record.run_id, error=detail
        )
        self._save()
        self._start_drain(Drain("pause", record.story_key))

    def _fan_out_hard_stop(self) -> None:
        """Stop every running worker run (and any this process holds a handle
        for) through the spawner with its launch handle, recording each
        ``stopped`` (`worker-stop`). The records are saved before they are
        journaled, so a journal that cannot be written loses no ``stopped``
        record (`Engine._fan_out_hard_stop_guarded` reports that fault)."""
        if not self.state.workers:
            return
        keys = list(dict.fromkeys([*self.state.in_flight_keys(), *self._worker_handles]))
        results = stop_worker_runs(
            self.paths.project,
            self.state,
            spawner=self._worker_spawner,
            keys=keys,
            handles=self._worker_handles,
        )
        for key, *_ in results:
            self._worker_handles.pop(key, None)
        self._save()
        for key, run_id, outcome, error in results:
            self.journal.append("worker-stop", story_key=key, run_id=run_id, outcome=outcome)
            if error is not None:
                self.journal.append("worker-stop-error", story_key=key, error=error)

    def _replay_defers_to_lane(self, task: StoryTask, *, landing_recorded: bool) -> bool:
        """A coordinator's queued BUILT unit integrates through the lane, in
        dispatch order, never ahead of it in the resume's replay pass. The
        exception is the lane's head whose landing is recorded: an integration
        cut short between its merge (and its worktree's teardown) and the save
        of its landing phase. The replay pass validates that record against the
        target and finishes the carry and post-landing writes without reopening
        the removed worktree (or pauses when the target does not hold it), where
        the lane would reopen it and escalate. The lane then retires it and runs
        its `_after_story` (`_lane_runs_after_story`)."""
        queued = self._coordinating and task.story_key in self.state.integration_queue
        return queued and not (landing_recorded and self._lane_head() == task.story_key)

    def _lane_runs_after_story(self, task: StoryTask) -> bool:
        """A coordinator's queued unit meets `_after_story` when the lane retires
        it (`_drain_lane`), not in the resume's replay pass."""
        return self._coordinating and task.story_key in self.state.integration_queue

    def _lane_head(self) -> str | None:
        """The integration lane's effective head: the first queued unit the lane
        would not retire as it stands (a task that is not terminal)."""
        for key in self.state.integration_queue:
            task = self.state.tasks.get(key)
            if task is not None and not task.terminal:
                return key
        return None

    def _worker_slots(self) -> int:
        """The slot count a worker run is told (``BMAD_LOOP_SLOTS``):
        ``max_parallel``, or the highest slot a worker record still holds when
        that is higher (a run `_settling` under a lowered max_parallel), so a
        re-dispatched worker's slot never exceeds its slot count."""
        held = [r.slot for r in self._worker_records().values() if r.state != "integrated"]
        return max([self.policy.scm.max_parallel, *held])

    def _candidate_verify_env(self) -> dict[str, str]:
        """A coordinating run's candidate ``[verify]`` pass gets a slot of its
        own, one past every worker's (`_worker_slots` + 1, as both
        ``BMAD_LOOP_SLOT`` and ``BMAD_LOOP_SLOTS``, so the pair stays 1-based and
        in range), so a suite that partitions ports or databases by slot never
        lands on a worker still verifying. A serial run's pass gets none."""
        if not self._coordinating:
            return {}
        reserved = self._worker_slots() + 1
        return envvars.slot_env(reserved, reserved)

    def _admission_wanted(self, records: Mapping[str, WorkerRecord]) -> bool:
        """Whether this tick would try to admit: nothing pending, or a slot free."""
        if not self.state.in_flight_keys() and not self.state.integration_queue:
            return True
        return free_slot(records, self.policy.scm.max_parallel) is not None

    def _config_drifted(self) -> bool:
        """Probe the on-disk config digest against the run's trusted one (the
        out-of-tree pin, else state's), then the plugin grant store against the
        grant set this run stamped, latching the first mismatch and its reason. A
        probe that raises counts as drift, and so does a grant stamp that cannot be
        read: a worker launched now would refuse the same way. A `RunStopped` (a
        stop signal landing mid-probe) is a stop, never drift."""
        if self._policy_drifted:
            return True
        pinned, _fault = runs.read_trusted_config_digest(self.paths.project, self.state.run_id)
        trusted = self.state.trusted_config_digest if pinned is None else pinned
        if self._probe(self._digest_probe) != trusted:
            self._latch_drift(_POLICY_DRIFT_REASON)
        else:
            stamp, _fault = runs.read_trusted_grants_digest(self.paths.project, self.state.run_id)
            if stamp is None or self._probe(self._grants_probe) != stamp:
                self._latch_drift(_GRANTS_DRIFT_REASON)
        return self._policy_drifted

    @staticmethod
    def _probe(probe: Callable[[], str]) -> str | None:
        """``probe()``, or None when it raises (drift, fail closed)."""
        try:
            return probe()
        except RunStopped:
            raise  # a hard stop landing mid-probe is a stop, never drift
        except Exception:  # noqa: BLE001 — an unreadable config is drift, fail closed
            return None

    def _latch_drift(self, reason: str) -> None:
        self._policy_drifted = True
        self._drift_reason = reason

    def _note_hold(
        self,
        key: str,
        reason: str,
        *,
        cause: str | None = None,
        stage: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Journal `admission-held` once per (ticket, reason) per process: ``cause``
        (a pick halt's), ``stage`` and ``detail`` (a pick-time pause's stage and
        reason) only when given. An ``overlap-serialized`` hold is journaled once
        per holder set too (its ``detail``), so a change of holder shows. Each
        optional field is a literal key of ``extra`` so the journal guard reads
        it."""
        noted: tuple[str, ...] = (key, reason)
        if reason == HOLD_OVERLAP_SERIALIZED:
            noted = (key, reason, detail or "")
        if noted in self._admission_noted:
            return
        self._admission_noted.add(noted)
        extra: dict[str, str] = {}
        if cause is not None:
            extra["cause"] = cause
        if stage is not None:
            extra["stage"] = stage
        if detail is not None:
            extra["detail"] = detail
        self.journal.append("admission-held", story_key=key or None, reason=reason, **extra)

    @contextlib.contextmanager
    def _quiet_pause_probe(self) -> Iterator[None]:
        """Run the coordinator's admission gates with ``_quiet_pauses`` on: a
        pick-time gate still raises its `RunPaused`, but journals no pause row and
        sends no notice, since admission holds the ticket rather than pausing the
        run. Restored in ``finally``, so any exception leaves the flag off."""
        self._quiet_pauses = True
        try:
            yield
        finally:
            self._quiet_pauses = False

    def _poll_workers(self) -> None:
        """Observe every running worker run once. An exited worker is classified
        from its ``worker-outcome.json`` (never its exit code): a BUILT or
        DEFERRED unit is adopted (`adopt_worker_unit`) into ``state.tasks``; a
        paused or outcome-less one keeps its reason in the record's ``detail``
        (a paused one its pause stage in ``pause_stage``, and at an approval
        stage the spec to review) and starts a drain (``usage-limit`` when the
        worker paused on a usage limit, carrying its reset facts; else
        ``pause``). An unreadable outcome or a refused adoption marks the record
        ``faulted`` and starts a pause drain (`_fault_worker`); the rest are
        still polled. The poll reads the outcome alone: a worker that finished
        without publishing (no outcome, or a stale pause an operator's resume
        answered) drains here, and the parent's resume republishes it from the
        worker's finished state (`_readopt_workers`)."""
        for key in self.state.in_flight_keys():
            record = WorkerRecord.from_dict(key, self.state.workers[key])
            run_dir = runs.run_dir_for(self.paths.project, record.run_id)
            liveness = self._worker_liveness(record, run_dir)
            outcome: dict[str, Any] | None = None
            if liveness == "dead":
                try:
                    outcome = workerrun.read_worker_outcome(run_dir)
                except workerrun.WorkerOutcomeError as e:
                    self._fault_worker(record, _unreadable_outcome_detail(e))
                    continue
            phase = outcome.get("phase") if outcome is not None else None
            pause = outcome.get("pause") if outcome is not None else None
            state = worker_state_from_observation(
                outcome_phase=phase if isinstance(phase, str) else None,
                paused=isinstance(pause, dict),
                liveness=liveness,
            )
            if state == "running":
                continue
            detail = ""
            pause_stage = ""
            if state in ("built", "deferred"):
                try:
                    task = adopt_worker_unit(
                        project=self.paths.project,
                        parent_run_dir=self.run_dir,
                        parent_run_id=self.state.run_id,
                        worker_run_dir=run_dir,
                        story_key=key,
                        dispatch_seq=record.dispatch_seq,
                        dispatch_base=record.dispatch_base,
                        on_degrade=lambda reason, key=key, run_id=record.run_id: (
                            self.journal.append(
                                "worker-handoff-dedupe-unread",
                                story_key=key,
                                run_id=run_id,
                                reason=reason,
                            )
                        ),
                    )
                except WorkerAdoptionError as e:
                    self._fault_worker(record, f"its unit cannot be adopted ({e})")
                    continue
                placeholder = self.state.tasks.get(key)
                if placeholder is not None:
                    # the re-cut history is the coordinator's, never the worker's
                    task.recut_count = placeholder.recut_count
                    task.recut_refs = list(placeholder.recut_refs)
                self.state.tasks[key] = task
            elif state == "paused":
                assert isinstance(pause, dict)
                detail = str(pause.get("reason") or "paused")
                pause_stage = str(pause.get("stage") or "")
                if pause_stage in APPROVAL_STAGES:
                    detail += self._worker_spec_hint(run_dir, key)
            elif outcome is None:
                detail = f"worker run {record.run_id} exited without an outcome"
                if self._config_drifted():
                    detail += f" ({self._drift_reason})"
            else:
                detail = f"worker run {record.run_id} ended in phase {phase or 'none'}"
            self._put_worker(replace(record, state=state, detail=detail, pause_stage=pause_stage))
            self._worker_handles.pop(key, None)
            self.journal.append(
                "worker-finished",
                story_key=key,
                run_id=record.run_id,
                outcome=state,
                phase=phase if isinstance(phase, str) else None,
                commit_sha=(outcome or {}).get("commit_sha"),
            )
            self._save()
            if state == "paused":
                assert isinstance(pause, dict)
                usage = detail.startswith(USAGE_LIMIT_REASON_PREFIX)
                self._start_drain(
                    Drain(
                        "usage-limit" if usage else "pause",
                        key,
                        reset_at=_str_or_none(pause.get("reset_at")),
                        limit_class=_str_or_none(pause.get("limit_class")),
                    )
                )
            elif state == "dead":
                self._start_drain(Drain("pause", key))

    def _drain_lane(self) -> bool:
        """Step the integration lane one retired head at a time until it makes no
        progress, running `_after_story` for each unit it retires (except an
        escalated one) before the next head integrates, as `Engine._loop` does
        after each story — so a done_checkpoint pause lands before anything
        behind it is merged, and is never lost to a later head's pause. Then
        settle the worker records. Returns whether anything was retired."""
        progressed = False
        try:
            while True:
                retired = self._integration_lane_step(limit=1)
                if not retired:
                    break
                progressed = True
                for key in retired:
                    task = self.state.tasks.get(key)
                    if task is not None and task.phase is not Phase.ESCALATED:
                        self._after_story(task)
        finally:
            self._settle_worker_records()
        return progressed

    def _settle_worker_records(self) -> None:
        """Mark every worker record the lane has retired ``integrated``."""
        settled = {
            k: r.to_dict()
            for k, r in settle_after_lane(
                self._worker_records(),
                self.state.integration_queue,
                self.state.integration_cursor,
            ).items()
        }
        if settled != self.state.workers:
            self.state.workers = settled
            self._save()

    def _dispatch_worker(self, key: str, *, recut: bool = False) -> None:
        """Register ``key``'s placeholder task (PENDING, its binding and the
        target tip as its dispatch base), stamp its dispatch order and enqueue it
        (`_record_dispatch`), record a running worker in a free slot, save, then
        start the worker run and record its pid. No work clock opens here: the
        worker run owns the unit's.

        ``recut``: re-dispatch a re-cut unit (`_redispatch_recut`) from the
        placeholder `_recut_unit` persisted, never a fresh pick; the save that
        records its new worker also takes it off `RunState.recut_pending`."""
        max_parallel = self.policy.scm.max_parallel
        slot = free_slot(self._worker_records(), max_parallel)
        if slot is None:
            raise RuntimeError(f"no free worker slot for {key} (max_parallel {max_parallel})")
        base = verify.rev_parse_revision(self.paths.repo_root, self.state.target_branch or "HEAD")
        task = self.state.tasks[key] if recut else self._dispatch_placeholder(key)
        task.dispatch_base = base
        self.state.tasks[key] = task
        self._record_dispatch(task)
        if recut:
            self.state.recut_pending.remove(key)
        record = WorkerRecord(
            story_key=key,
            run_id=self._new_worker_run_id(),
            slot=slot,
            pid=0,
            dispatch_seq=task.dispatch_seq,
            dispatch_base=base,
            state="running",
        )
        self._put_worker(record)
        self._save()
        self._spawn_worker(record)
        extra: dict[str, int] = {}
        if recut:
            extra["recut"] = task.recut_count or 0
        self.journal.append(
            "worker-dispatched",
            story_key=key,
            run_id=record.run_id,
            slot=slot,
            dispatch_seq=task.dispatch_seq,
            dispatch_base=base,
            **extra,
        )

    # ---------------------------------------------------------------- re-cut

    def _recut_requested(self, task: StoryTask, trigger: str) -> bool:
        """Whether ``task``'s candidate failure on ``trigger`` re-cuts it
        (`worktree_flow.UnitRecut`) instead of escalating it: only while
        `_step_lane` drains the lane (never a resume's replay pass), only in a
        coordinator, and only as `decide_recut` allows under ``[parallel]
        recut_attempts`` / ``recut_on``."""
        if not self._lane_recut_armed or self.state.worker_of is not None:
            return False
        if trigger not in ("conflict", "verify"):
            return False
        parallel = self.policy.parallel
        decision = decide_recut(
            cast(RecutTrigger, trigger),
            attempts=task.recut_count or 0,
            limit=parallel.recut_attempts,
            recut_on=frozenset(parallel.recut_on),
        )
        return decision.action == "recut"

    def _recut_unit(self, sig: UnitRecut) -> None:
        """Re-cut the unit `UnitRecut` names, after the integration lock released:
        its candidate failed, and it is re-dispatched from the current target
        instead of escalated.

        In order: the unit's commit is kept under a preserve ref
        (`orphan_preserve_ref_name`, ``-recut``: the ``refs/attempt-preserve-dirty``
        family `prune_preserve_refs` bounds), and an edit to a skip-worktree-pinned
        hook config, which that commit cannot hold, is written to a forensic patch
        (`WorktreeFlow.write_recut_forensics`, journaled `unit-closed` with its
        ``patch`` after `unit-recut`, removed again (best-effort, a fault named in
        the pause reason) when the re-cut pauses below);
        the work source undoes its
        landing-assumed writes (`_reopen_unlanded_close`, non-degrading: a fault
        pauses at ``story-gate`` with the task still BUILT in the lane and its
        close obligation kept, so the resume integrates it again and re-cuts it
        if it fails again) and walks its
        record back (`_recut_walk_back`); the task moves BUILT → PENDING and is
        replaced by its re-cut placeholder (`StoryTask.recut_placeholder`), leaves
        the lane, its worker record reads ``recut`` and it joins
        `RunState.recut_pending`, its scope latched to serial under ``[parallel]
        serialize_after_overlap`` (`_recut_scope`); all saved before `unit-recut` (and a first
        `overlap-latched`) is journaled. The candidate and the old unit worktree
        are torn down last, best-effort: a crash before then leaves orphans the
        orphan reconcile and ``clean`` reclaim, never a queued unit with no
        worktree. The old worker run's branch is kept."""
        key = sig.key
        task = self.state.tasks[key]
        record = WorkerRecord.from_dict(key, self.state.workers[key])
        repo = self.paths.repo_root
        head = task.commit_sha or verify.rev_parse_revision(repo, f"refs/heads/{task.branch}")
        ref = orphan_preserve_ref_name(self.state.run_id, head, kind="recut")
        try:
            verify.create_ref(repo, ref, head)
        except verify.GitError as e:
            # an earlier re-cut of the same commit (a crash before the save) made it
            try:
                kept = verify.ref_revision(repo, ref)
            except verify.GitError:
                raise e from None
            if kept != head:
                raise
        patch = self._worktree_flow.write_recut_forensics(task, (task.recut_count or 0) + 1)
        try:
            try:
                self._reopen_unlanded_close(task, may_degrade=False)
            except (deferredwork.LedgerReadError, OSError) as e:
                # journaled `sweep-bundle-reopen-failed` already; nothing is saved yet
                reason = (
                    f"re-cutting {key}: its landing-assumed writes could not be undone "
                    f"({type(e).__name__}: {e}); it stays built in the integration lane "
                    f"with its close on record — repair the deferred-work ledger, then "
                    f"`bmad-loop resume {self.state.run_id}`, which integrates it again and "
                    f"re-cuts it if it fails again"
                )
                gates.notify(self.policy, self.run_dir, f"re-cut refused: {key}", reason)
                raise RunPaused(reason, PAUSE_STORY_GATE, key) from e
            self._recut_walk_back(task)
        except RunPaused as pause:
            # no re-cut happened, so no `unit-closed` names the patch: a resume
            # that re-cuts writes it again, one that lands or escalates the unit
            # records the worktree its own way. Best-effort: a removal fault must
            # not replace the pause the lane drains and settles on, so it is
            # named in the pause's own (persisted) reason instead.
            if patch is not None:
                try:
                    patch.unlink(missing_ok=True)
                except OSError as e:
                    pause.reason = (
                        f"{pause.reason}; the re-cut forensic patch {patch} could not "
                        f"be removed ({type(e).__name__}: {e}) and stays"
                    )
                    pause.args = (pause.reason,)
            raise
        advance(task, Phase.PENDING)
        new = task.recut_placeholder(ref)
        self.state.tasks[key] = new
        self.state.integration_queue.remove(key)
        self._put_worker(replace(record, state="recut", pid=0, pid_identity=None))
        self.state.recut_pending.append(key)
        latched: str | None = None
        if self.policy.parallel.serialize_after_overlap:
            scope = self._recut_scope(new)
            if scope not in self.state.overlap_latched:
                self.state.overlap_latched = sorted({*self.state.overlap_latched, scope})
                latched = scope
        self._save()
        self.journal.append(
            "unit-recut",
            story_key=key,
            trigger=sig.trigger,
            attempt=new.recut_count,
            preserve_ref=ref,
            worker_run=record.run_id,
            reason=sig.reason,
        )
        if latched is not None:
            self.journal.append(
                "overlap-latched", scope=latched, story_key=key, trigger=sig.trigger
            )
        if patch is not None:
            self.journal.append(
                "unit-closed", story_key=key, branch=task.branch, kept=False, patch=str(patch)
            )
        discard_candidate_worktree(repo, candidate_worktree_path(self.run_dir, key), self.run_dir)
        if task.worktree_path:
            discard_worktree(
                repo,
                task.worktree_path,
                "",
                run_dir=self.run_dir,
                root=self._worktree_flow.mount_confinement_root(task),
                on_teardown_degraded=lambda msg: self.journal.append(
                    "worktree-teardown-degraded", story_key=key, error=msg
                ),
            )

    def _redispatch_recut(self) -> None:
        """Dispatch each re-cut unit (`RunState.recut_pending`, in order) from the
        current target while a worker slot is free and fewer than ``max_parallel``
        workers are in flight (`_dispatch_worker` with ``recut``), as admission
        checks: a run resumed under a lowered ``max_parallel`` can still hold a
        live worker in a slot above it, which `free_slot` alone does not count. A unit whose scope is latched to serial waits while another
        unit of that scope is in flight, queued, or re-cut pending ahead of it
        (`overlap_hold`; `admission-held` ``overlap-serialized``, naming the
        holders). It runs before admission and outside its gates, so a re-cut
        never counts against ``max_stories``: its key is already dispatched."""
        latched = frozenset(self.state.overlap_latched)
        max_parallel = self.policy.scm.max_parallel
        ahead: list[str] = []
        for key in list(self.state.recut_pending):
            if (
                len(self.state.in_flight_keys()) >= max_parallel
                or free_slot(self._worker_records(), max_parallel) is None
            ):
                break
            task = self.state.tasks.get(key)
            if task is None:
                continue
            scope = self._recut_scope(task)
            others = dict.fromkeys(
                [*self.state.in_flight_keys(), *self.state.integration_queue, *ahead]
            )
            holders = sorted(
                k
                for k in others
                if k != key
                and k in self.state.tasks
                and self._recut_scope(self.state.tasks[k]) == scope
            )
            ahead.append(key)
            hold = overlap_hold(scope, latched=latched, busy=frozenset([scope] if holders else []))
            if hold is not None:
                self._note_hold(key, hold, detail=", ".join(holders))
                continue
            self._dispatch_worker(key, recut=True)

    def _spawn_worker(self, record: WorkerRecord) -> None:
        """Start ``record``'s worker run (already saved ``running``) and record its pid."""
        key = record.story_key
        handle = self._worker_spawner.spawn(
            WorkerSpawnRequest(
                project=self.paths.project,
                parent_run_id=self.state.run_id,
                unit=key,
                base=record.dispatch_base,
                run_id=record.run_id,
                slot=record.slot,
                slots=self._worker_slots(),
                log_path=worker_log_path(self.run_dir, key),
            )
        )
        self._worker_handles[key] = handle
        self._put_worker(replace(record, pid=handle.pid, pid_identity=handle.identity))
        self._save()

    def _new_worker_run_id(self) -> str:
        """A fresh run id no run dir and no recorded worker already uses."""
        taken = {str(r.get("run_id", "")) for r in self.state.workers.values()}
        while True:
            run_id = runs.new_run_id()
            if run_id not in taken and not runs.run_dir_for(self.paths.project, run_id).exists():
                return run_id
