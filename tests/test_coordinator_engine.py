"""The parallel fan-out coordinator (`TicketsEngine._coordinate`) driven end to
end through `engine.run()`: admission caps, overlap, the prerequisite and epic
holds, dispatch-ordered integration, the worker-drain pause and the
config-drift hold; and the drain/stop/resume semantics — a paused worker drains
its running siblings before the run pauses once, a usage limit pauses the run
once (the latch), a lane-raised pause waits for running workers, a graceful
stop drains and integrates, a hard stop reaches every worker, and a resumed
coordinator re-adopts live workers and re-dispatches dead ones without landing
an adopted unit ahead of its unfinished head.

Every test builds a `TicketsEngine` on the `project_v7` sandbox over an injected
`FakeTicketTree`, with a `FakeWorkerSpawner` standing in for the worker-run
processes: a "worker" is a real branch and worktree cut from the dispatch base,
one real commit, a persisted worker `RunState` and a real
`worker-outcome.json`, so adoption, the integration lane and the merge onto the
target all run for real. The tick sleep is a `TickClock` that drives the
workers between ticks and trips a deadlock guard. Zero LLM tokens, no tmux, no
real-spawn budget (the fake tree never spawns `tickets.py`).
"""

from __future__ import annotations

import argparse
import dataclasses
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeTicketTree, V7Layout, git, ticket_row
from test_coordinator_io import _add_submodule
from test_tickets_engine import (
    _builds,
    _gate_ledger,
    _MountTree,
    _plan_status,
    _policy,
    _v6_keys,
    _write_plan,
)

from bmad_loop import childrun, cli
from bmad_loop import coordinator_flow as coordinator_flow_mod
from bmad_loop import coordinator_io, runs
from bmad_loop import tickets_engine as tickets_engine_mod
from bmad_loop import ticketstore, verify, workerrun
from bmad_loop.adapters.base import SessionResult, SessionSpec
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.bmadconfig import load_paths
from bmad_loop.coordinator import (
    HOLD_EPIC_BARRIER,
    HOLD_OVERLAP_SERIALIZED,
    HOLD_PICK_HALT,
    HOLD_PICK_PAUSE,
    HOLD_POLICY_DRIFT,
    HOLD_PREREQUISITE_PENDING,
    Drain,
    WorkerRecord,
)
from bmad_loop.coordinator_io import WorkerAdoptionError, WorkerHandle, WorkerSpawnRequest
from bmad_loop.engine import RunPaused, RunStopped
from bmad_loop.escalation import USAGE_LIMIT_REASON_PREFIX
from bmad_loop.journal import Journal, load_state, save_state, state_lock
from bmad_loop.model import (
    PAUSE_ESCALATION,
    PAUSE_PLAN_CHECKPOINT,
    PAUSE_SPEC_APPROVAL,
    PAUSE_STORY_CHECKPOINT,
    PAUSE_STORY_GATE,
    PAUSE_TICKET_TREE,
    PAUSE_WORKER_DRAIN,
    Phase,
    RunState,
    StoryTask,
    TicketBinding,
    TokenUsage,
    VerifyOutcome,
)
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.policy import (
    EnvironmentPolicy,
    LimitsPolicy,
    ParallelPolicy,
    Policy,
    ScmPolicy,
    VerifyPolicy,
)
from bmad_loop.runs import STOP_REQUEST_FILE
from bmad_loop.tickets_engine import TicketsEngine
from bmad_loop.tickettree import TicketsCrashed, TicketsV6KeyUnreadable
from bmad_loop.workspace import candidate_worktree_path, unit_branch_name, unit_worktrees_dir
from bmad_loop.worktree_flow import UnitRecut, WorktreeFlow

# ------------------------------------------------------------------ fakes


class FakeWorkerSpawner:
    """An in-process `coordinator_io.WorkerSpawner`: no process is started.

    ``spawn`` records the `WorkerSpawnRequest` (``requests``, in spawn order),
    runs the optional ``on_spawn(req)`` hook, and returns a `WorkerHandle` with a
    fake pid and no ``proc``. The test then plays the worker run out:

    * ``complete(key, phase=Phase.BUILT)`` does what a worker run that built its
      unit leaves behind — a real branch and worktree under the worker run's own
      dir, cut from the request's ``base``; one commit adding ``unit-<key>.txt``;
      a saved worker `RunState` (``worker_of`` the coordinator, ``finished``,
      ``story_filter`` the key, one task in ``phase`` with its commit, branch,
      worktree, identity, baseline/dispatch base and the coordinator's ticket
      binding); and ``worker-outcome.json`` through `workerrun`. Returns the
      unit commit sha (also in ``commits[key]``). ``before_commit(worktree)``,
      when given, runs in the unit worktree just before that commit, so what it
      stages (a submodule a build initialized) is part of the recorded commit.
      ``harvested_deferrals``, when given, is recorded on the worker task as the
      findings its build harvested (a DEFERRED worker leaves their carry to the
      coordinator).
    * ``die(key)`` makes the worker exit with no outcome file.
    * ``pause(key, reason, *, usage=None, stage=PAUSE_ESCALATION)`` leaves a
      worker run paused (``paused_*`` set, ``usage=(reset_at, limit_class)`` the
      usage-limit facts) with its outcome written: on an escalation its task is
      ESCALATED; at any other ``stage`` it waits at DEV_VERIFY with a spec (a
      plan checkpoint also sets ``plan_checkpoint_pending``).

    ``liveness`` reads ``"alive"`` for a spawned worker until it is completed,
    paused, killed or stopped, ``"dead"`` after; ``forced[run_id]`` overrides
    it until the worker is played out. ``resume`` and ``stop`` record their
    calls (``resumes``, ``stops``); ``resume`` revives the run (its latest
    request stays the one ``complete`` plays out), ``stop`` ends it. ``events``
    is the ordered log of ``("spawn" | "complete" | "die" | "pause", key)``."""

    def __init__(self, on_spawn: Callable[[WorkerSpawnRequest], None] | None = None) -> None:
        self.on_spawn = on_spawn
        self.requests: list[WorkerSpawnRequest] = []
        self.events: list[tuple[str, str]] = []
        self.commits: dict[str, str] = {}
        self.resumes: list[tuple[Path, str, Path, int, int]] = []
        self.stops: list[Path] = []
        self._dead: set[str] = set()  # worker run ids that exited
        self.forced: dict[str, str] = {}  # run id -> liveness override
        self._next_pid = 40000

    # -- the WorkerSpawner protocol

    def spawn(self, req: WorkerSpawnRequest) -> WorkerHandle:
        self.requests.append(req)
        self.events.append(("spawn", req.unit))
        if self.on_spawn is not None:
            self.on_spawn(req)
        self._next_pid += 1
        return WorkerHandle(req.run_id, pid=self._next_pid, proc=None)

    def resume(
        self, project: Path, run_id: str, log_path: Path, *, slot: int, slots: int
    ) -> WorkerHandle:
        self.resumes.append((project, run_id, log_path, slot, slots))
        self._dead.discard(run_id)
        self.forced.pop(run_id, None)
        self._next_pid += 1
        return WorkerHandle(run_id, pid=self._next_pid, proc=None)

    def liveness(self, run_dir: Path, handle: WorkerHandle | None) -> str:
        del handle
        if run_dir.name in self.forced:
            return self.forced[run_dir.name]
        return "dead" if run_dir.name in self._dead else "alive"

    def stop(
        self, run_dir: Path, handle: WorkerHandle | None, *, pid: int, identity: float | None
    ) -> str:
        del handle, pid, identity
        self.stops.append(run_dir)
        self._dead.add(run_dir.name)
        return "stopped"

    # -- the test's side: play a worker run out

    def request(self, key: str) -> WorkerSpawnRequest:
        """The (latest) spawn request for ``key``."""
        return next(r for r in reversed(self.requests) if r.unit == key)

    def running(self) -> list[str]:
        """Keys spawned and neither completed nor killed, in spawn order."""
        return [r.unit for r in self.requests if r.run_id not in self._dead]

    def complete(
        self,
        key: str,
        phase: Phase = Phase.BUILT,
        *,
        before_commit: Callable[[Path], None] | None = None,
        harvested_deferrals: list[dict[str, Any]] | None = None,
    ) -> str:
        req = self.request(key)
        project = req.project
        parent = load_state(runs.run_dir_for(project, req.parent_run_id))
        binding = parent.tasks[key].ticket
        worker_dir = runs.run_dir_for(project, req.run_id)
        worker_dir.mkdir(parents=True, exist_ok=True)
        worktree = unit_worktrees_dir(worker_dir) / safe_segment(key)
        branch = unit_branch_name(
            req.run_id,
            key,
            "story",
            epic_segment=binding.epic_slug if binding is not None else None,
        )
        verify.worktree_add(project, worktree, branch, base=req.base, create=True)
        (worktree / f"unit-{key}.txt").write_text(f"built {key}\n", encoding="utf-8")
        git(worktree, "add", f"unit-{key}.txt")
        if before_commit is not None:
            before_commit(worktree)
        git(worktree, "commit", "-q", "-m", f"build {key}")
        sha = git(worktree, "rev-parse", "HEAD")
        task = StoryTask(
            story_key=key,
            epic=0,
            phase=phase,
            commit_sha=sha,
            branch=branch,
            worktree_path=str(worktree),
            worktree_identity=root_identity_record(worktree),
            baseline_commit=req.base,
            dispatch_base=req.base,
            ticket=binding,
            harvested_deferrals=list(harvested_deferrals or []),
        )
        state = RunState(
            run_id=req.run_id,
            project=str(project),
            started_at="now",
            initiative=parent.initiative,
            initiative_folder=parent.initiative_folder,
            source="tickets",
            story_filter=key,
            max_stories=1,
            target_branch=parent.target_branch,
            worker_of=req.parent_run_id,
            worker_slot=req.slot,
            worker_slots=req.slots,
            worker_base=req.base,
            finished=True,
            tasks={key: task},
        )
        save_state(worker_dir, state)
        workerrun.write_worker_outcome(worker_dir, workerrun.build_worker_outcome(state))
        self._dead.add(req.run_id)
        self.forced.pop(req.run_id, None)
        self.commits[key] = sha
        self.events.append(("complete", key))
        return sha

    def die(self, key: str) -> None:
        req = self.request(key)
        runs.run_dir_for(req.project, req.run_id).mkdir(parents=True, exist_ok=True)
        self._dead.add(req.run_id)
        self.forced.pop(req.run_id, None)
        self.events.append(("die", key))

    def pause(
        self,
        key: str,
        reason: str,
        *,
        usage: tuple[str, str] | None = None,
        stage: str = PAUSE_ESCALATION,
    ) -> None:
        req = self.request(key)
        project = req.project
        parent = load_state(runs.run_dir_for(project, req.parent_run_id))
        worker_dir = runs.run_dir_for(project, req.run_id)
        worker_dir.mkdir(parents=True, exist_ok=True)
        escalated = stage == PAUSE_ESCALATION
        task = StoryTask(
            story_key=key,
            epic=0,
            phase=Phase.ESCALATED if escalated else Phase.DEV_VERIFY,
            attempt=1,
            baseline_commit=req.base,
            dispatch_base=req.base,
            ticket=parent.tasks[key].ticket,
            spec_file=None if escalated else str(worker_dir / f"spec-{key}.md"),
            plan_checkpoint_pending=stage == PAUSE_PLAN_CHECKPOINT,
        )
        state = RunState(
            run_id=req.run_id,
            project=str(project),
            started_at="now",
            initiative=parent.initiative,
            initiative_folder=parent.initiative_folder,
            source="tickets",
            story_filter=key,
            max_stories=1,
            target_branch=parent.target_branch,
            worker_of=req.parent_run_id,
            worker_slot=req.slot,
            worker_slots=req.slots,
            worker_base=req.base,
            tasks={key: task},
        )
        state.record_pause(
            reason,
            stage,
            key,
            reset_at=usage[0] if usage else None,
            limit_class=usage[1] if usage else None,
        )
        save_state(worker_dir, state)
        workerrun.write_worker_outcome(worker_dir, workerrun.build_worker_outcome(state))
        self._dead.add(req.run_id)
        self.forced.pop(req.run_id, None)
        self.events.append(("pause", key))


class TickClock:
    """The coordinator's injected tick sleep: counts ticks, calls ``on_tick(n)``
    (n from 1) so a test can play workers out between ticks, and raises
    ``AssertionError("deadlock")`` past ``limit`` ticks."""

    def __init__(self, on_tick: Callable[[int], None] | None = None, limit: int = 50) -> None:
        self.on_tick = on_tick
        self.limit = limit
        self.ticks = 0

    def __call__(self, seconds: float) -> None:
        del seconds
        self.ticks += 1
        if self.ticks > self.limit:
            raise AssertionError("deadlock")
        if self.on_tick is not None:
            self.on_tick(self.ticks)


class Digest:
    """A mutable config-digest holder for ``digest_probe``."""

    def __init__(self, value: str) -> None:
        self.value = value

    def __call__(self) -> str:
        return self.value


# ------------------------------------------------------------------ harness


@pytest.fixture(autouse=True)
def _no_real_spawner(monkeypatch):
    """Belt and braces: a test that forgets to inject the fake must never launch a
    real `bmad-loop run` process."""

    def refuse(self, req):  # pragma: no cover - only on a harness bug
        raise AssertionError(f"real worker spawn attempted for {req.unit}")

    monkeypatch.setattr("bmad_loop.coordinator_io.ProcessWorkerSpawner.spawn", refuse)


@pytest.fixture(autouse=True)
def _no_real_pid_probe(monkeypatch):
    """The fake spawner's pids are made up: a resumed coordinator must never probe
    the real process table for them."""
    monkeypatch.setattr("bmad_loop.coordinator_io._recorded_pid_alive", lambda pid, identity: False)


def _scm(max_parallel: int) -> ScmPolicy:
    return ScmPolicy(
        isolation="worktree",
        branch_per="story",
        merge_strategy="merge",
        delete_branch=False,
        max_parallel=max_parallel,
    )


def _coord_policy(max_parallel: int = 2) -> Policy:
    # Built directly, like `_policy()`: no policy.toml round-trip, so none of
    # `policy.loads`' max_parallel > 1 checks (they are tested in test_policy).
    return dataclasses.replace(_policy(), scm=_scm(max_parallel))


def _tree(layout: V7Layout, **groups: Any) -> FakeTicketTree:
    return FakeTicketTree.from_rows(layout.project, initiative=layout.initiative, **groups)


def make_coordinator(
    layout: V7Layout,
    tree: FakeTicketTree,
    *,
    spawner: FakeWorkerSpawner,
    clock: TickClock,
    digest: Digest | None = None,
    max_parallel: int = 2,
    script: list | None = None,
    state: RunState | None = None,
    parallel: ParallelPolicy | None = None,
) -> tuple[TicketsEngine, MockAdapter, Digest]:
    """A tickets engine over ``layout`` reading ``tree`` (the mount's own tree
    for a unit worktree, as `make_engine`'s worktree tests route it), pinned to
    the main checkout's branch, with the fake spawner, the tick clock and a
    digest probe that matches the run's trusted digest until the test flips it.
    ``state`` resumes a persisted coordinator instead of starting a new run."""
    main = layout.project
    paths = load_paths(main, want_tickets=True)
    run_dir = main / ".bmad-loop" / "runs" / "test-run"
    if state is None:
        state = RunState(
            run_id="test-run",
            project=str(main),
            started_at="now",
            initiative=layout.initiative,
            initiative_folder=str(layout.initiative_folder),
            target_branch=verify.current_branch(main),
        )
    holder = digest or Digest(state.trusted_config_digest)
    adapter = MockAdapter(list(script or []))
    engine = TicketsEngine(
        paths=paths,
        policy=(
            _coord_policy(max_parallel)
            if parallel is None
            else dataclasses.replace(_coord_policy(max_parallel), parallel=parallel)
        ),
        adapter=adapter,
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        ticket_tree_factory=lambda root, pin, folder=None: (
            tree if root == main else _MountTree(tree, main, root)
        ),
        worker_spawner=spawner,
        coordinator_sleep=clock,
        digest_probe=holder,
    )
    # the grant set the run launched with, as `compose_run` stamps it
    runs.write_trusted_grants_digest(
        main, state.run_id, coordinator_flow_mod._live_grants_digest(main)
    )
    return engine, adapter, holder


def _kinds(engine: TicketsEngine, kind: str) -> list[dict]:
    return [e for e in engine.journal.entries() if e.get("kind") == kind]


def _holds(engine: TicketsEngine, reason: str) -> list[str | None]:
    return [e.get("story_key") for e in _kinds(engine, "admission-held") if e["reason"] == reason]


def _target(engine: TicketsEngine) -> str:
    return engine.state.target_branch


def _on_target(layout: V7Layout, engine: TicketsEngine, sha: str) -> bool:
    return verify.is_ancestor(layout.project, sha, f"refs/heads/{_target(engine)}")


def _landed_order(layout: V7Layout, engine: TicketsEngine, spawner: FakeWorkerSpawner) -> list[str]:
    """The keys whose unit commits reached the target, in the order the target's
    first-parent history landed them (oldest first)."""
    chain = git(
        layout.project, "rev-list", "--first-parent", "--reverse", f"refs/heads/{_target(engine)}"
    ).splitlines()
    order: list[str] = []
    for rev in chain:
        for key, sha in spawner.commits.items():
            if key not in order and verify.is_ancestor(layout.project, sha, rev):
                order.append(key)
    return order


# ------------------------------------------------------------------ tests


def test_coordinator_caps_workers_at_max_parallel(project_v7):
    """Three independent tickets at `max_parallel = 2`: two workers are spawned
    before any completes, the third only once a slot frees (after the first
    completes), every unit lands DONE on the target and the run finishes."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()
    peak: list[int] = []

    def on_tick(n: int) -> None:
        peak.append(len(spawner.running()))
        if n == 4:  # well past the point the second slot filled
            spawner.complete("1.1")
        if n == 6:
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:4] == [
        ("spawn", "1.1"),
        ("spawn", "1.2"),
        ("complete", "1.1"),
        ("spawn", "1.3"),
    ]
    assert max(peak) == 2
    assert [r.slot for r in spawner.requests] == [1, 2, 1]
    assert {r.slots for r in spawner.requests} == {2}
    state = load_state(engine.run_dir)
    assert state.finished
    assert {k: t.phase for k, t in state.tasks.items()} == {
        "1.1": Phase.DONE,
        "1.2": Phase.DONE,
        "1.3": Phase.DONE,
    }
    assert all(_on_target(project_v7, engine, sha) for sha in spawner.commits.values())
    assert {r["state"] for r in state.workers.values()} == {"integrated"}
    assert [e["story_key"] for e in _kinds(engine, "worker-dispatched")] == ["1.1", "1.2", "1.3"]


def test_coordinator_overlaps_independent_tickets_behind_barrier_files(project_v7, tmp_path):
    """Two independent tickets whose workers each finish only once the OTHER has
    started (barrier files written at spawn): the coordinator must run them
    concurrently, or the tick clock's deadlock guard trips. Both land.
    Ablations (performed): (1) force `limit = 1` in `_admit` — at
    `max_parallel = 2` one slot is all that is free once the first worker runs,
    so this is a no-op and the test still PASSES; (2) serialize admission
    (`free = 1 - len(in_flight)` in `_admit`) and the second worker never starts
    while the first runs — this FAILS with the deadlock guard."""
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))

    def started(req: WorkerSpawnRequest) -> None:
        (barrier / f"{req.unit}.started").write_text("", encoding="utf-8")

    spawner = FakeWorkerSpawner(on_spawn=started)
    done: set[str] = set()

    def on_tick(n: int) -> None:
        del n
        for key, other in (("1.1", "1.2"), ("1.2", "1.1")):
            if key not in done and (barrier / f"{other}.started").exists():
                if (barrier / f"{key}.started").exists():
                    spawner.complete(key)
                    done.add(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert done == {"1.1", "1.2"}
    assert spawner.events[:2] == [("spawn", "1.1"), ("spawn", "1.2")]
    state = load_state(engine.run_dir)
    assert state.finished
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


def _edit_shared_line(text: str) -> Callable[[Path], None]:
    """A ``before_commit`` hook that rewrites the first line of ``shared.txt`` (a
    file each unit creates from nothing) to ``text`` and stages it, so two units
    given different texts conflict on the same line when composed."""

    def edit(worktree: Path) -> None:
        (worktree / "shared.txt").write_text(f"{text}\n", encoding="utf-8")
        git(worktree, "add", "shared.txt")

    return edit


def test_candidate_conflict_drains_and_pauses_today(project_v7):
    """Characterization of a content conflict with re-cut off (the default
    `[parallel] recut_attempts = 0`). Same-epic siblings `1.1` and `1.2` both
    write the first line of `shared.txt`. `1.1` lands first. `1.2`'s candidate
    then conflicts while `1.3` still runs, so `1.2` escalates
    (`story-escalated`, ESCALATED) and its lane pause starts a ``pause`` drain
    that freezes the lane. The drain waits for `1.3` (adopted BUILT, not landed),
    then the run pauses once on `1.2`'s content conflict. No `unit-recut` row is journaled. This test pins today's behavior
    and must pass unchanged with re-cut off."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if n == 8:
            spawner.complete("1.3")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3"]
    assert spawner.events.index(("spawn", "1.3")) < spawner.events.index(("complete", "1.2"))
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == Phase.DONE
    assert state.tasks["1.2"].phase == Phase.ESCALATED
    # the lane stays frozen under the pause: `1.3` is adopted but not landed
    assert state.tasks["1.3"].phase == Phase.BUILT
    assert state.workers["1.3"]["state"] == "built"
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    assert not _on_target(project_v7, engine, spawner.commits["1.3"])
    [escalated] = _kinds(engine, "story-escalated")
    assert escalated["story_key"] == "1.2"
    assert "content conflict against the target" in escalated["reason"]
    [started] = _kinds(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("pause", "1.2")
    [lane] = _kinds(engine, "drain-lane-paused")
    assert (lane["stage"], lane["story_key"]) == (PAUSE_ESCALATION, "1.2")
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_ESCALATION, "1.2")
    assert "content conflict against the target" in (state.paused_reason or "")
    assert len(_kinds(engine, "run-paused")) == 1
    assert _kinds(engine, "unit-recut") == []


def _attempts(spawner: FakeWorkerSpawner, key: str) -> int:
    """How many worker runs ``key`` was dispatched to."""
    return sum(1 for r in spawner.requests if r.unit == key)


def _recompleted(spawner: FakeWorkerSpawner, key: str, text: str | None = None) -> bool:
    """Play out ``key``'s re-cut worker run (its second dispatch) once it runs,
    writing ``text`` to the shared line when given. Whether it was played."""
    if _attempts(spawner, key) == 2 and key in spawner.running():
        hook = _edit_shared_line(text) if text is not None else None
        spawner.complete(key, before_commit=hook)
        return True
    return False


def _git_rev(layout: V7Layout, rev: str) -> str:
    return git(layout.project, "rev-parse", "--verify", rev)


def test_conflicting_sibling_is_recut_and_lands_without_pause(project_v7):
    """`[parallel] recut_attempts = 1`: same-epic siblings `1.1` and `1.2` write
    the same line. `1.1` lands; `1.2`'s candidate conflicts, so instead of
    escalating it is re-cut (`unit-recut`, its commit kept under a preserve ref
    that resolves to it), its worktree and candidate torn down, and it is
    re-dispatched from the target tip `1.1` landed (`worker-dispatched`,
    ``recut`` 1). The re-built unit lands cleanly and the run finishes: no
    pause, no `story-escalated`.
    Ablation (performed): `_recut_requested` returning False makes `1.2`
    escalate and the run pause — this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    first: dict[str, str] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            first["1.2"] = spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    old_run = spawner.request("1.2").run_id if spawner.requests else None

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    state = load_state(engine.run_dir)
    assert state.finished
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert _kinds(engine, "story-escalated") == []
    assert _kinds(engine, "run-paused") == []
    assert _kinds(engine, "drain-started") == []
    [recut] = _kinds(engine, "unit-recut")
    assert (recut["story_key"], recut["trigger"], recut["attempt"]) == ("1.2", "conflict", 1)
    assert "content conflict against the target" in recut["reason"]
    ref = recut["preserve_ref"]
    assert ref.startswith("refs/attempt-preserve-dirty/test-run-") and ref.endswith("-recut")
    assert _git_rev(project_v7, ref) == first["1.2"]
    first_req, second_req = [r for r in spawner.requests if r.unit == "1.2"]
    assert recut["worker_run"] == first_req.run_id
    assert old_run is None or old_run == first_req.run_id
    # re-dispatched from the tip `1.1` landed, which the final merge sits on
    target = f"refs/heads/{_target(engine)}"
    assert second_req.base != first_req.base
    assert _git_rev(project_v7, f"{target}^1") == second_req.base
    assert verify.is_ancestor(project_v7.project, spawner.commits["1.1"], second_req.base)
    assert _on_target(project_v7, engine, spawner.commits["1.2"])
    assert not _on_target(project_v7, engine, first["1.2"])
    redispatched = [e for e in _kinds(engine, "worker-dispatched") if e["story_key"] == "1.2"]
    assert [e.get("recut") for e in redispatched] == [None, 1]
    assert redispatched[1]["dispatch_base"] == second_req.base
    [latched] = _kinds(engine, "overlap-latched")
    assert (latched["story_key"], latched["trigger"]) == ("1.2", "conflict")
    assert state.overlap_latched == [latched["scope"]] == ["epic-cart"]
    assert state.recut_pending == []
    assert state.tasks["1.2"].recut_count == 1
    assert state.tasks["1.2"].recut_refs == [ref]
    # the conflicted attempt's unit worktree and candidate are gone
    old_dir = runs.run_dir_for(project_v7.project, first_req.run_id)
    assert not (unit_worktrees_dir(old_dir) / safe_segment("1.2")).exists()
    assert not candidate_worktree_path(engine.run_dir, "1.2").exists()


def test_recut_records_pinned_config_edit_before_teardown(project_v7, monkeypatch):
    """A re-cut unit whose worktree holds an edit to a skip-worktree-pinned hook
    config (``pinned_config_rewrites``) has that edit written to
    ``failed/<key>/recut-<attempt>.patch`` (`WorktreeFlow.write_recut_forensics`)
    before its worktree is torn down, journaled `unit-closed` with the patch:
    the ``-recut`` preserve ref holds only the unit commit the pin kept the edit
    out of. The re-dispatched unit lands as usual.
    Ablation (performed): drop the `write_recut_forensics` call in
    `_recut_unit` -> FAILED (no patch, the edit dies with the worktree)."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    real_recut = engine._recut_unit
    worktrees: list[Path] = []

    def recut(sig: UnitRecut) -> None:
        # the worker's provisioning pinned `hooks.json`; its build then edited it
        task = engine.state.tasks[sig.key]
        worktree = Path(task.worktree_path)
        worktrees.append(worktree)
        (worktree / "hooks.json").write_text('{"model": "edited"}\n', encoding="utf-8")
        task.pinned_config_rewrites = {
            "hooks.json": {"dialect": "claude", "text": '{"model": "pinned"}\n'}
        }
        real_recut(sig)

    monkeypatch.setattr(engine, "_recut_unit", recut)

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert len(_kinds(engine, "unit-recut")) == 1
    patch = engine.run_dir / "failed" / safe_segment("1.2") / "recut-1.patch"
    text = patch.read_text(encoding="utf-8")
    assert "hooks.json: changed outside the relay hooks (keys: model)" in text
    assert '# +{"model": "edited"}' in text
    [closed] = [e for e in _kinds(engine, "unit-closed") if e["story_key"] == "1.2"]
    assert (closed["patch"], closed["kept"]) == (str(patch), False)
    assert worktrees and not worktrees[0].exists()
    state = load_state(engine.run_dir)
    assert state.tasks["1.2"].phase == Phase.DONE
    assert state.tasks["1.2"].pinned_config_rewrites == {}


def test_recut_pause_removes_its_pinned_config_patch(project_v7, monkeypatch):
    """A re-cut that writes its pinned-config patch and then pauses (its
    walk-back refuses) removes the patch again: no re-cut happened, so no
    `unit-closed` names it, and a resume that lands or escalates the unit
    instead must not find a stranded ``recut-1.patch``.
    Ablation (performed): drop the unlink in `_recut_unit`'s `RunPaused` path
    -> FAILED (the patch stays with no `unit-closed` row)."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    real_recut = engine._recut_unit
    written: list[bool] = []

    def recut(sig: UnitRecut) -> None:
        task = engine.state.tasks[sig.key]
        worktree = Path(task.worktree_path)
        (worktree / "hooks.json").write_text('{"model": "edited"}\n', encoding="utf-8")
        task.pinned_config_rewrites = {
            "hooks.json": {"dialect": "claude", "text": '{"model": "pinned"}\n'}
        }
        real_recut(sig)

    def refuse(task: StoryTask) -> None:
        written.append((engine.run_dir / "failed" / safe_segment("1.2") / "recut-1.patch").exists())
        engine._pause_rearm(task, "simulated refusal")

    monkeypatch.setattr(engine, "_recut_unit", recut)
    monkeypatch.setattr(engine, "_recut_walk_back", refuse)

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert written == [True]
    assert not (engine.run_dir / "failed" / safe_segment("1.2") / "recut-1.patch").exists()
    assert _kinds(engine, "unit-recut") == []
    assert [e for e in _kinds(engine, "unit-closed") if e["story_key"] == "1.2"] == []
    state = load_state(engine.run_dir)
    assert state.tasks["1.2"].phase == Phase.BUILT and "1.2" in state.integration_queue
    assert state.paused_stage == PAUSE_TICKET_TREE


def test_recut_budget_spent_escalates_with_kept_refs(project_v7):
    """`recut_attempts = 1` and the re-cut conflicts again: `1.1` lands, `1.2`
    conflicts and is re-cut; meanwhile `1.3` rewrites the same line on top of
    `1.1` and lands, so the re-built `1.2` conflicts once more. With its re-cut
    spent it escalates as today, and the reason names the kept attempt's ref."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if _attempts(spawner, "1.2") == 2 and "1.3" in spawner.running():
            spawner.complete("1.3", before_commit=_edit_shared_line("from 1.3"))
        elif "1.3" not in spawner.running():
            _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1, serialize_after_overlap=False),
    )

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3", "1.2"]
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == state.tasks["1.3"].phase == Phase.DONE
    assert state.tasks["1.2"].phase == Phase.ESCALATED
    [recut] = _kinds(engine, "unit-recut")
    [escalated] = _kinds(engine, "story-escalated")
    assert escalated["story_key"] == "1.2"
    assert "content conflict against the target" in escalated["reason"]
    assert (
        f"re-cut 1 time(s) before, kept attempts at {recut['preserve_ref']}" in escalated["reason"]
    )
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_ESCALATION, "1.2")
    assert state.overlap_latched == []


def test_recut_latches_epic_and_holds_sibling(project_v7):
    """`1.2` is re-cut while its same-epic sibling `1.3` still runs: the re-cut
    latches the epic to serial (`overlap-latched`), so `1.2` waits re-cut
    pending (`admission-held`, ``overlap-serialized``, naming `1.3`) and is
    re-dispatched only once `1.3` is no longer pending. All three land.
    Ablation (performed): drop the `overlap_hold` check in
    `_redispatch_recut` and `1.2` is re-dispatched while `1.3` runs — this
    FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if n == 9:
            spawner.complete("1.3")
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3", "1.2"]
    assert spawner.events.index(("complete", "1.3")) < len(spawner.events) - 1 - (
        spawner.events[::-1].index(("spawn", "1.2"))
    )
    held = [e for e in _kinds(engine, "admission-held") if e["reason"] == HOLD_OVERLAP_SERIALIZED]
    assert [(e["story_key"], e["detail"]) for e in held] == [("1.2", "1.3")]
    assert len(_kinds(engine, "overlap-latched")) == 1
    state = load_state(engine.run_dir)
    assert state.finished
    assert {k: t.phase for k, t in state.tasks.items()} == dict.fromkeys(
        ("1.1", "1.2", "1.3"), Phase.DONE
    )
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.3", "1.2"]


def test_after_dependent_held_while_prerequisite_recut_pending(project_v7):
    """`1.3` is `after` `1.2`. `1.2` is re-cut and waits re-cut pending (the
    epic latched while `1.4` runs). A slot is free, but `1.3` stays held: a
    re-cut-pending unit is still pending integration. `1.3` is dispatched only
    after the re-built `1.2` lands, from a base holding it.
    Ablation (performed): drop `recut_pending` from the tickets `_admit`
    pending set and `1.3` is spawned while `1.2` is re-cut pending — this
    FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(
            ticket_row("1.1"),
            ticket_row("1.2"),
            ticket_row("1.3", after=("2",)),
            ticket_row("1.4"),
        ),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if n == 9:
            spawner.complete("1.4")
        _recompleted(spawner, "1.2", "from 1.2, re-cut")
        if "1.3" in spawner.running():
            spawner.complete("1.3")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.4", "1.2", "1.3"]
    recompleted = len(spawner.events) - 1 - spawner.events[::-1].index(("complete", "1.2"))
    assert spawner.events.index(("spawn", "1.3")) > recompleted
    assert verify.is_ancestor(
        project_v7.project, spawner.commits["1.2"], spawner.request("1.3").base
    )
    state = load_state(engine.run_dir)
    assert state.finished
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.4", "1.2", "1.3"]


def test_recut_does_not_consume_max_stories(project_v7):
    """`max_stories` equals the ticket count: the re-cut `1.2` is still
    re-dispatched (it reuses its dispatched key) and lands, and the run
    finishes with both tickets DONE."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    engine.max_stories = 2

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert len(_kinds(engine, "unit-recut")) == 1


def test_recut_attempts_zero_keeps_todays_drain(project_v7):
    """`recut_attempts = 0` stated outright (with the other re-cut keys set):
    the conflicting `1.2` escalates and the run pauses as before, with no
    re-cut, no latch and nothing re-cut pending. (The default-policy shape is
    pinned by `test_candidate_conflict_drains_and_pauses_today`.)"""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(
            recut_attempts=0, recut_on=("conflict", "verify"), serialize_after_overlap=True
        ),
    )

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    state = load_state(engine.run_dir)
    assert state.tasks["1.2"].phase == Phase.ESCALATED
    [escalated] = _kinds(engine, "story-escalated")
    assert "re-cut" not in escalated["reason"]
    assert _kinds(engine, "unit-recut") == [] == _kinds(engine, "overlap-latched")
    assert state.recut_pending == [] == state.overlap_latched


def test_recut_requested_only_while_the_lane_drains(project_v7):
    """`_recut_requested` allows a re-cut only while `_step_lane` drains the
    lane (``_lane_recut_armed``): a candidate failure reached anywhere else, a
    merge the resume's replay pass runs itself included, escalates, whatever
    the policy.
    Ablation (performed): drop the ``_lane_recut_armed`` check and the unarmed
    call returns True — this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=FakeWorkerSpawner(),
        clock=TickClock(),
        parallel=ParallelPolicy(recut_attempts=1, recut_on=("conflict", "verify")),
    )
    task = StoryTask(story_key="1.1", epic="epic-cart")

    assert engine._recut_requested(task, "conflict") is False
    assert engine._recut_requested(task, "verify") is False
    engine._lane_recut_armed = True
    assert engine._recut_requested(task, "conflict") is True
    assert engine._recut_requested(task, "verify") is True


def test_recut_pause_survives_a_patch_removal_fault(project_v7, monkeypatch):
    """The re-cut's walk-back pauses and the forensic patch then cannot be
    removed: the pause still reaches the lane (the run pauses at
    ``ticket-tree``, it does not crash), and its reason names the patch that
    stays.
    Ablation (performed): drop the `OSError` guard around the unlink in
    `_recut_unit` — the `PermissionError` replaces the pause, the run crashes
    and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    real_recut = engine._recut_unit
    patch = engine.run_dir / "failed" / safe_segment("1.2") / "recut-1.patch"
    real_unlink = Path.unlink

    def recut(sig: UnitRecut) -> None:
        task = engine.state.tasks[sig.key]
        worktree = Path(task.worktree_path)
        (worktree / "hooks.json").write_text('{"model": "edited"}\n', encoding="utf-8")
        task.pinned_config_rewrites = {
            "hooks.json": {"dialect": "claude", "text": '{"model": "pinned"}\n'}
        }
        real_recut(sig)

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == patch:
            raise PermissionError("simulated: patch is locked")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(engine, "_recut_unit", recut)
    monkeypatch.setattr(
        engine, "_recut_walk_back", lambda task: engine._pause_rearm(task, "simulated refusal")
    )
    monkeypatch.setattr(Path, "unlink", unlink)

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_TICKET_TREE
    assert "simulated refusal" in (state.paused_reason or "")
    assert str(patch) in (state.paused_reason or "")
    assert "PermissionError" in (state.paused_reason or "")
    assert patch.exists()
    assert state.tasks["1.2"].phase == Phase.BUILT and "1.2" in state.integration_queue


def test_resume_recuts_a_queued_built_unit_through_the_lane(project_v7, monkeypatch):
    """The host is lost after `1.1` advanced the target and before its
    `unit-merged`, with `1.2` (writing the same line) adopted BUILT behind it.
    The resume's replay pass leaves both queued units to the lane, so `1.2`'s
    conflict on resume is re-cut (`unit-recut`), not escalated, and the run
    finishes.
    Ablation (performed): make `TicketsEngine._replay_defers_to_lane` return
    False — the replay pass integrates `1.2` itself, unarmed, and escalates it;
    this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    first, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    real_append = first.journal.append

    def host_lost(kind: str, **fields: Any) -> None:
        if kind == "unit-merged" and fields.get("story_key") == "1.1":
            raise RuntimeError("host lost after the target advanced")
        real_append(kind, **fields)

    # a scoped context, not `monkeypatch.undo()`: undo would also revert the
    # autouse fixtures' patches (the fake pid probe, the state-root isolation)
    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(first.journal, "append", host_lost)
        assert first.run().crashed
    crashed = load_state(first.run_dir)
    assert crashed.integration_queue == ["1.1", "1.2"]
    assert crashed.tasks["1.2"].phase is Phase.BUILT
    assert _kinds(first, "unit-recut") == []

    def resumed_tick(n: int) -> None:
        del n
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    resumed = _resumed(first)
    resumed.clear_pause()  # `bmad-loop resume` clears the crash too
    second, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(resumed_tick),
        state=resumed,
        parallel=ParallelPolicy(recut_attempts=1),
    )

    summary = second.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert _kinds(second, "story-escalated") == []
    [recut] = _kinds(second, "unit-recut")
    assert (recut["story_key"], recut["trigger"]) == ("1.2", "conflict")
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    final = load_state(second.run_dir)
    assert final.finished
    assert {final.tasks[k].phase for k in ("1.1", "1.2")} == {Phase.DONE}
    assert _on_target(project_v7, second, spawner.commits["1.2"])


@pytest.mark.parametrize("resume_parallel", [2, 1])
def test_crash_between_recut_save_and_redispatch_dispatches_once(
    project_v7, monkeypatch, resume_parallel
):
    """The coordinator crashes right after `_recut_unit` saved `1.2` re-cut
    pending (its record ``recut``, pid 0), before the re-dispatch. The resume
    re-dispatches `1.2` exactly once, even with max_parallel lowered to 1 (a
    ``recut`` record is a unit not landed, so the run keeps coordinating until
    it drains), and the run finishes with both units landed.
    Ablation (performed): make `_settling` ignore unsettled units and the
    max_parallel=1 resume no longer coordinates the re-cut unit — this FAILS.
    (Dropping the ``recut`` skip in `_readopt_workers` still passes here: the
    old run's BUILT outcome re-reads ``running`` and the re-dispatch replaces
    it, so that skip is defence in depth, not pinned by this test.)"""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def first_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    def crash(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("simulated crash after the re-cut save")

    # a scoped context, not `monkeypatch.undo()`: undo would also revert the
    # autouse fixtures' patches (the fake pid probe, the state-root isolation)
    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(coordinator_flow_mod, "discard_candidate_worktree", crash)
        first, _, _ = make_coordinator(
            project_v7,
            tree,
            spawner=spawner,
            clock=TickClock(first_tick),
            parallel=ParallelPolicy(recut_attempts=1),
        )
        summary = first.run()
    assert summary.crashed, "the simulated crash must surface"
    crashed = load_state(first.run_dir)
    assert crashed.recut_pending == ["1.2"]
    assert crashed.workers["1.2"]["state"] == "recut"
    assert crashed.workers["1.2"]["pid"] == 0
    assert _attempts(spawner, "1.2") == 1

    def resumed_tick(n: int) -> None:
        del n
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    resumed = _resumed(first)
    resumed.clear_pause()  # `bmad-loop resume` clears the crash too

    engine, _, _ = make_coordinator(
        project_v7,
        _tree(project_v7, others=(ticket_row("1.1"), ticket_row("1.2"))),
        spawner=spawner,
        clock=TickClock(resumed_tick),
        max_parallel=resume_parallel,
        state=resumed,
        parallel=ParallelPolicy(recut_attempts=1),
    )
    assert engine._coordinating is True

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    assert len(_kinds(engine, "unit-recut")) == 1
    redispatched = [e for e in _kinds(engine, "worker-dispatched") if e["story_key"] == "1.2"]
    assert [e.get("recut") for e in redispatched] == [None, 1]
    assert _kinds(engine, "worker-readopted") == []
    final = load_state(engine.run_dir)
    assert final.finished and final.recut_pending == []
    assert final.tasks["1.2"].phase == Phase.DONE
    assert final.workers["1.2"]["state"] == "integrated"
    assert _on_target(project_v7, engine, spawner.commits["1.2"])


def test_recut_redispatch_waits_for_a_sibling_above_a_lowered_max_parallel(project_v7, monkeypatch):
    """`1.2` is re-cut while sibling `1.3` still builds in slot 3, and the
    coordinator crashes right after the re-cut save. The resume lowers
    max_parallel to 1 (latch off, so nothing else holds `1.2`): slot 1 is free
    but `1.3` is still in flight, so `1.2`'s replacement waits until `1.3`
    settles, and never two workers run at once.
    Ablation (performed): drop the in-flight count in `_redispatch_recut`
    (`free_slot` alone) — `1.2` is re-dispatched beside `1.3` and this FAILS."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()
    parallel = ParallelPolicy(recut_attempts=1, serialize_after_overlap=False)

    def first_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))

    def crash(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("simulated crash after the re-cut save")

    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(coordinator_flow_mod, "discard_candidate_worktree", crash)
        first, _, _ = make_coordinator(
            project_v7,
            tree,
            spawner=spawner,
            clock=TickClock(first_tick),
            max_parallel=3,
            parallel=parallel,
        )
        assert first.run().crashed
    crashed = load_state(first.run_dir)
    assert crashed.recut_pending == ["1.2"]
    assert crashed.workers["1.3"]["state"] == "running"
    assert crashed.workers["1.3"]["slot"] == 3

    def resumed_tick(n: int) -> None:
        if n == 3 and "1.3" in spawner.running():
            spawner.complete("1.3")
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    resumed = _resumed(first)
    resumed.clear_pause()  # `bmad-loop resume` clears the crash too
    engine, _, _ = make_coordinator(
        project_v7,
        _tree(project_v7, others=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))),
        spawner=spawner,
        clock=TickClock(resumed_tick),
        max_parallel=1,
        state=resumed,
        parallel=parallel,
    )
    in_flight_at_spawn: list[list[str]] = []
    real_spawn = engine._spawn_worker

    def spawn(record: WorkerRecord) -> None:
        in_flight_at_spawn.append(engine.state.in_flight_keys())
        real_spawn(record)

    monkeypatch.setattr(engine, "_spawn_worker", spawn)

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert in_flight_at_spawn == [["1.2"]]
    assert _attempts(spawner, "1.2") == 2
    final = load_state(engine.run_dir)
    assert final.finished and final.recut_pending == []
    assert {final.tasks[k].phase for k in ("1.1", "1.2", "1.3")} == {Phase.DONE}


def test_drain_report_lists_recut_pending(project_v7):
    """`1.2` is re-cut while its same-epic sibling `1.3` runs, so the latch
    holds it re-cut pending; then `1.3`'s worker pauses on an escalation. The
    drain settles with nothing running and the run pauses on `1.3`, its reason
    naming `1.2` as re-cut and re-dispatched on resume; `1.2` stays re-cut
    pending in the saved state.
    Ablation (performed): drop ``recut_pending`` from `_settle_drain`'s
    `drain_pause` call and the reason no longer names `1.2` — this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3")),
    )
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if "1.2" in holder["engine"].state.recut_pending and "1.3" in spawner.running():
            spawner.pause("1.3", reason="escalated: needs a human", stage=PAUSE_ESCALATION)

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    holder["engine"] = engine

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert _attempts(spawner, "1.2") == 1
    state = load_state(engine.run_dir)
    assert state.recut_pending == ["1.2"]
    assert state.workers["1.2"]["state"] == "recut"
    assert state.paused_story_key == "1.3"
    assert "re-cut, re-dispatches on resume: 1.2" in (state.paused_reason or "")


def _shared_store_state(layout: V7Layout) -> RunState:
    """A fresh coordinator state over a shared store (T3, the nested store
    repository of `project_v7_store_repo`), its topology recorded from the real
    probe as `runsetup` stamps it."""
    topology = ticketstore.assess_store(load_paths(layout.project, want_tickets=True), "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T3"
    return RunState(
        run_id="test-run",
        project=str(layout.project),
        started_at="now",
        initiative=layout.initiative,
        initiative_folder=str(layout.initiative_folder),
        target_branch=verify.current_branch(layout.project),
        store_topology=topology.to_dict(),
    )


def _builds_plan(tree: FakeTicketTree, key: str, text: str, plan: Path) -> Callable[[Path], None]:
    """A ``before_commit`` hook for a build that writes the shared line and
    leaves ``plan`` at ``built`` (the fake's row following), as build-auto does."""
    edit = _edit_shared_line(text)

    def build(worktree: Path) -> None:
        edit(worktree)
        _write_plan(plan, "built")
        tree.finds[key] = dataclasses.replace(tree.finds[key], row=ticket_row(key, status="built"))

    return build


def test_recut_walks_shared_store_plan_back(project_v7_store_repo):
    """A shared store: the re-cut `1.2`'s worker left its one shared plan at
    ``built``. Before the re-dispatch it is walked back to ``ready-for-dev``
    (``mark`` reason ``rollback``, the worker run already over), so the new
    build starts over; that build leaves it ``built`` again and the unit lands.
    Ablation (performed): make `TicketsEngine._recut_walk_back` a no-op and the
    re-dispatch sees the plan still ``built`` — this FAILS."""
    layout = project_v7_store_repo
    tree = _tree(layout, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    plans = {key: Path(tree.finds[key].plan) for key in ("1.1", "1.2")}
    at_redispatch: list[str] = []

    def on_spawn(req: WorkerSpawnRequest) -> None:
        if req.unit == "1.2" and _attempts(spawner, "1.2") == 2:
            at_redispatch.append(_plan_status(plans["1.2"]))

    spawner = FakeWorkerSpawner(on_spawn)

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete(
                "1.1", before_commit=_builds_plan(tree, "1.1", "from 1.1", plans["1.1"])
            )
        if n == 5:
            spawner.complete(
                "1.2", before_commit=_builds_plan(tree, "1.2", "from 1.2", plans["1.2"])
            )
        if _attempts(spawner, "1.2") == 2 and "1.2" in spawner.running():
            spawner.complete(
                "1.2", before_commit=_builds_plan(tree, "1.2", "from 1.2, re-cut", plans["1.2"])
            )

    real_mark = tree.mark

    def mark(ref, target, **kw):
        result = real_mark(ref, target, **kw)
        if result.outcome == "written":
            _write_plan(plans[ref], target)
        return result

    tree.mark = mark  # type: ignore[method-assign]
    engine, _, _ = make_coordinator(
        layout,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        state=_shared_store_state(layout),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    assert engine.paths.shared_store is not None

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    assert at_redispatch == ["ready-for-dev"]
    rollback = [m for m in tree.marks if m.reason == "rollback"]
    assert [(m.ref, m.target, m.expected_plan, m.outcome) for m in rollback] == [
        ("1.2", "ready-for-dev", plans["1.2"], "written")
    ]
    assert _plan_status(plans["1.2"]) in ("built", "done")
    state = load_state(engine.run_dir)
    assert state.tasks["1.2"].phase == Phase.DONE


def test_crash_after_recut_walk_back_recuts_again_on_resume(project_v7_store_repo, monkeypatch):
    """A shared store: the coordinator dies right after `_recut_walk_back` marked
    `1.2`'s plan ``ready-for-dev``, before `_recut_unit` saved the re-cut, so the
    saved unit still reads BUILT and queued. The resume's replay pass defers it
    to the lane (`_replay_defers_to_lane`), whose re-composed candidate conflicts
    again: the re-cut finishes (the preserve ref already exists, the walk-back
    finds the plan already walked back and marks nothing more), `1.2` is
    re-dispatched once and lands with its plan built.
    Ablation (performed): drop the existing-ref tolerance around `create_ref` in
    `_recut_unit` and the resume crashes on the re-cut — this FAILS."""
    layout = project_v7_store_repo
    tree = _tree(layout, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    plans = {key: Path(tree.finds[key].plan) for key in ("1.1", "1.2")}
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete(
                "1.1", before_commit=_builds_plan(tree, "1.1", "from 1.1", plans["1.1"])
            )
        if n == 5:
            spawner.complete(
                "1.2", before_commit=_builds_plan(tree, "1.2", "from 1.2", plans["1.2"])
            )
        if _attempts(spawner, "1.2") == 2 and "1.2" in spawner.running():
            spawner.complete(
                "1.2", before_commit=_builds_plan(tree, "1.2", "from 1.2, re-cut", plans["1.2"])
            )

    real_mark = tree.mark

    def mark(ref, target, **kw):
        result = real_mark(ref, target, **kw)
        if result.outcome == "written":
            _write_plan(plans[ref], target)
        return result

    tree.mark = mark  # type: ignore[method-assign]
    real_walk_back = TicketsEngine._recut_walk_back

    def walk_back_then_crash(self: TicketsEngine, task: StoryTask) -> None:
        real_walk_back(self, task)
        raise RuntimeError("simulated crash after the walk-back mark")

    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(TicketsEngine, "_recut_walk_back", walk_back_then_crash)
        first, _, _ = make_coordinator(
            layout,
            tree,
            spawner=spawner,
            clock=TickClock(on_tick),
            state=_shared_store_state(layout),
            parallel=ParallelPolicy(recut_attempts=1),
        )
        summary = first.run()
    assert summary.crashed, "the simulated crash must surface"
    crashed = load_state(first.run_dir)
    assert crashed.tasks["1.2"].phase == Phase.BUILT
    assert crashed.integration_queue == ["1.2"] and crashed.recut_pending == []
    assert _plan_status(plans["1.2"]) == "ready-for-dev"
    resumed = _resumed(first)
    resumed.clear_pause()  # `bmad-loop resume` clears the crash too

    engine, _, _ = make_coordinator(
        layout,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        state=resumed,
        parallel=ParallelPolicy(recut_attempts=1),
    )
    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    [row] = _kinds(engine, "unit-recut")
    assert (row["story_key"], row["trigger"], row["attempt"]) == ("1.2", "conflict", 1)
    rollback = [m for m in tree.marks if m.reason == "rollback"]
    assert [(m.ref, m.target, m.outcome) for m in rollback] == [("1.2", "ready-for-dev", "written")]
    final = load_state(engine.run_dir)
    assert final.tasks["1.2"].phase == Phase.DONE and final.tasks["1.2"].recut_count == 1
    assert _plan_status(plans["1.2"]) in ("built", "done")


def test_recut_t1_needs_no_mark(project_v7):
    """In place (T1) under worktree isolation the re-cut unit's built plan lived
    in its unit worktree, which the re-cut discards: nothing is marked or
    discarded, and the re-dispatched unit lands. Not ablation-backed: with the
    shared-store gate dropped it still passes, since the main checkout's plan
    never reads past ``ready-for-dev`` before landing; the gate is defence in
    depth."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        _recompleted(spawner, "1.2", "from 1.2, re-cut")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    assert engine.paths.shared_store is None

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert len(_kinds(engine, "unit-recut")) == 1
    assert (tree.marks, tree.discards) == ([], [])


def test_recut_walk_back_refuses_while_the_worker_may_be_live(project_v7_store_repo):
    """The walk-back marks a shared plan only once the unit's worker run is
    over: a record that does not read ``built``, or a worker process that does
    not read dead, pauses at ``ticket-tree`` with nothing marked. Ablation
    (performed): drop the record/liveness check in `_recut_walk_back` and the
    plan is marked under a live worker — this FAILS."""
    layout = project_v7_store_repo
    tree = _tree(layout, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    _write_plan(plan, "built")
    tree.finds["1.1"] = dataclasses.replace(
        tree.finds["1.1"], row=ticket_row("1.1", status="built")
    )
    spawner = FakeWorkerSpawner()
    engine, _, _ = make_coordinator(
        layout, tree, spawner=spawner, clock=TickClock(), state=_shared_store_state(layout)
    )
    task = StoryTask(story_key="1.1", epic=0, phase=Phase.BUILT)
    task.ticket = tickets_engine_mod.ticket_binding(tree.finds["1.1"])
    engine.state.tasks["1.1"] = task
    for state, live in (("running", "dead"), ("built", "alive")):
        engine.state.workers["1.1"] = WorkerRecord(
            story_key="1.1",
            run_id="w-1",
            slot=1,
            pid=0,
            dispatch_seq=1,
            dispatch_base="x",
            state=state,
        ).to_dict()
        spawner.forced["w-1"] = live
        with pytest.raises(RunPaused) as caught:
            engine._recut_walk_back(task)
        assert caught.value.stage == PAUSE_TICKET_TREE
        assert "not finished" in caught.value.reason
    assert tree.marks == []
    spawner.forced["w-1"] = "dead"
    engine._recut_walk_back(task)
    assert [(m.ref, m.target, m.reason) for m in tree.marks] == [
        ("1.1", "ready-for-dev", "rollback")
    ]


def test_recut_walk_back_pause_drains_running_siblings(project_v7, monkeypatch):
    """A re-cut whose walk-back pauses (`_pause_rearm`, ``ticket-tree``) while a
    sibling still builds is a lane pause like any other: `1.2` conflicts and is
    re-cut, its walk-back refuses, and a ``pause`` drain starts and waits for
    `1.3` (adopted BUILT, not landed) before the run pauses once at
    ``ticket-tree``. `1.2` stays BUILT in the lane, not re-cut.
    Ablation (performed): the `UnitRecut` handler back beside, not inside, the
    `RunPaused` handler in `_step_lane` -> FAILED (no drain, the run pauses at
    once with `1.3` still running)."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            spawner.complete("1.2", before_commit=_edit_shared_line("from 1.2"))
        if n == 8:
            spawner.complete("1.3")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1),
    )

    def refuse(task: StoryTask) -> None:
        engine._pause_rearm(task, "simulated refusal")

    monkeypatch.setattr(engine, "_recut_walk_back", refuse)

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3"]
    assert spawner.events.index(("spawn", "1.3")) < spawner.events.index(("complete", "1.2"))
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == Phase.DONE
    assert state.tasks["1.2"].phase == Phase.BUILT and "1.2" in state.integration_queue
    assert state.tasks["1.3"].phase == Phase.BUILT
    assert state.workers["1.3"]["state"] == "built"
    assert state.recut_pending == []
    assert _kinds(engine, "unit-recut") == []
    [started] = _kinds(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("pause", "1.2")
    [lane] = _kinds(engine, "drain-lane-paused")
    assert (lane["stage"], lane["story_key"]) == (PAUSE_TICKET_TREE, "1.2")
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_TICKET_TREE, "1.2")
    assert "simulated refusal" in (state.paused_reason or "")
    assert len(_kinds(engine, "run-paused")) == 1


def _run_real_worker(
    spawner: FakeWorkerSpawner,
    layout: V7Layout,
    tree: FakeTicketTree,
    key: str,
    text: str,
    policy: Policy,
    usage: TokenUsage,
    on_build: Callable[[], None] = lambda: None,
) -> TicketsEngine:
    """Play ``key``'s latest worker run out with a REAL in-process worker engine
    (`Engine._worker_loop`) instead of the fake: seeded as the CLI seeds one
    (`workerrun.WorkerSeed.from_parent` over the coordinator's saved state, its
    ``carry`` stamped as ``worker_carry`` like `runsetup.build_run_state`), one
    mock build session spending ``usage`` that writes ``text`` to the shared line
    and leaves the plan ``built`` in the unit worktree (``on_build`` runs inside
    that session, e.g. to advance the worked-time clock). Marks the run dead and
    records its commit, as ``complete`` does."""
    req = spawner.request(key)
    main = layout.project
    parent = load_state(runs.run_dir_for(main, req.parent_run_id))
    seed = workerrun.WorkerSeed.from_parent(
        parent, unit=key, base=req.base, slot=req.slot, slots=req.slots
    )
    plan = Path(tree.finds[key].plan)
    # each attempt opens on a base whose plan is unbuilt (T1: the built plan
    # lived in the discarded attempt's worktree)
    tree.finds[key] = dataclasses.replace(tree.finds[key], row=ticket_row(key))

    def build(spec: SessionSpec) -> SessionResult:
        on_build()
        cwd = Path(spec.cwd)
        _edit_shared_line(text)(cwd)
        here = cwd / plan.relative_to(main)
        ticket = key.rsplit(".", 1)[-1]
        _write_plan(here, "built", ticket=ticket, baseline=verify.rev_parse_head(cwd))
        tree.finds[key] = dataclasses.replace(tree.finds[key], row=ticket_row(key, status="built"))
        result = {"workflow": "auto-dev", "spec_file": str(here), "status": "built"}
        return SessionResult(status="completed", result_json=result)

    worker_dir = runs.run_dir_for(main, req.run_id)
    state = RunState(
        run_id=req.run_id,
        project=str(main),
        started_at="now",
        initiative=seed.initiative,
        initiative_folder=seed.initiative_folder,
        source="tickets",
        story_filter=key,
        max_stories=1,
        target_branch=seed.target_branch,
        worker_of=seed.worker_of,
        worker_slot=seed.slot,
        worker_slots=seed.slots,
        worker_base=seed.base,
        worker_carry=seed.carry,
    )
    worker = TicketsEngine(
        paths=load_paths(main, want_tickets=True),
        policy=policy,
        adapter=MockAdapter([build], usage_per_session=usage),
        run_dir=worker_dir,
        journal=Journal(worker_dir),
        state=state,
        ticket_tree_factory=lambda root, pin, folder=None: (
            tree if root == main else _MountTree(tree, main, root)
        ),
    )
    summary = worker.run()
    assert not summary.paused and not summary.crashed, summary.crash_error
    task = load_state(worker_dir).tasks[key]
    assert task.phase == Phase.BUILT and task.commit_sha
    spawner._dead.add(req.run_id)
    spawner.commits[key] = task.commit_sha
    spawner.events.append(("complete", key))
    return worker


def test_recut_tokens_accrue_across_attempts(project_v7, wall):
    """Each worker session spends 80k weighted tokens against a
    ``max_tokens_per_story`` of 100k, between one attempt and two. `1.2`'s
    first attempt stays under it; its re-cut worker starts from that spend
    (the seed's carry), so its session crosses the cap: the advisory warning
    fires exactly once, in the second attempt. The adopted task's tokens are
    the sum over both attempts, and so is its worked time: the wall clock
    advances only inside each build session (100s, then 250s), so the total
    is exactly 350s.
    Ablation (performed): drop the `apply_spend_carry` call in
    `Engine._worker_loop` and the second attempt sees only its own 80k — no
    warning, half the tokens — this FAILS. Ablation (performed): drop the
    ``worked_s`` / ``restart_worked_s`` carry in `StoryTask.apply_spend_carry`
    and the total reads only the second attempt's 250s — this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    usage = TokenUsage(input_tokens=15_000, output_tokens=5_000, cache_read_tokens=600_000)
    policy = dataclasses.replace(
        _coord_policy(2),
        limits=LimitsPolicy(max_tokens_per_story=100_000),
        parallel=ParallelPolicy(recut_attempts=1),
    )
    spawner = FakeWorkerSpawner()
    workers: list[TicketsEngine] = []

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", before_commit=_edit_shared_line("from 1.1"))
        if n == 5:
            workers.append(
                _run_real_worker(
                    spawner,
                    project_v7,
                    tree,
                    "1.2",
                    "from 1.2",
                    policy,
                    usage,
                    on_build=lambda: wall.tick(100.0),
                )
            )
        if _attempts(spawner, "1.2") == 2 and "1.2" in spawner.running():
            workers.append(
                _run_real_worker(
                    spawner,
                    project_v7,
                    tree,
                    "1.2",
                    "from 1.2, re-cut",
                    policy,
                    usage,
                    on_build=lambda: wall.tick(250.0),
                )
            )

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    engine.policy = policy

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    assert len(_kinds(engine, "unit-recut")) == 1
    first, second = workers
    assert _kinds(first, "token-budget-exceeded") == []
    [warned] = _kinds(second, "token-budget-exceeded")
    assert (warned["story_key"], warned["weighted"], warned["budget"]) == ("1.2", 160_000, 100_000)
    first_task = load_state(first.run_dir).tasks["1.2"]
    task = load_state(engine.run_dir).tasks["1.2"]
    assert task.phase == Phase.DONE
    assert task.tokens.total == 2 * usage.total == 2 * first_task.tokens.total
    assert task.token_budget_warned is True
    assert len(task.sessions) == 2
    # the re-cut worker minted its sessions under a fresh generation, so no id of
    # the discarded attempt's is one of its own
    assert (first_task.generation, task.generation) == (0, 1)
    assert len({record.task_id for record in task.sessions}) == 2
    assert first_task.worked_s == 100.0
    assert task.worked_s == 100.0 + 250.0
    assert (task.recut_count, len(task.recut_refs)) == (1, 1)


@pytest.mark.parametrize(
    ("recut_on", "env_fault", "failing", "verify_candidate", "recut"),
    [
        pytest.param(("conflict",), False, "1.2", "if-moved", False, id="conflict-only-escalates"),
        pytest.param(("conflict", "verify"), False, "1.2", "if-moved", True, id="verify-recuts"),
        pytest.param(
            ("conflict", "verify"), True, "1.2", "if-moved", False, id="env-fault-escalates"
        ),
        pytest.param(("conflict", "verify"), False, "1.1", "always", False, id="unmoved-escalates"),
    ],
)
def test_recut_on_verify(
    project_v7, monkeypatch, recut_on, env_fault, failing, verify_candidate, recut
):
    """`1.1` integrates first; once it lands, `1.2`'s candidate composes on a
    target that moved since its dispatch. ``failing``'s first candidate
    `[verify]` fails (`1.1`'s runs only under ``[scm] verify_candidate =
    "always"``). When `1.2` fails, with
    ``verify`` in ``[parallel] recut_on`` the unit is re-cut (`unit-recut`,
    trigger ``verify``), re-built on the new target and lands; without it, or
    when the failure is an environment fault, it escalates and the run pauses as
    before. When `1.1` fails, its target never moved since its dispatch, so the
    failure is its own: it escalates without a re-cut even with ``verify`` in
    ``recut_on``.
    Ablation (performed): drop the ``verify`` re-cut branch in
    `WorktreeFlow._verify_candidate_or_escalate` and the verify-recuts row
    escalates — this FAILS; drop its ``env_fault`` exclusion (re-cut first) and
    the env-fault row re-cuts — this FAILS; drop its target-moved comparison and
    the unmoved-escalates row re-cuts — this FAILS."""
    policy = dataclasses.replace(
        _policy(),
        scm=dataclasses.replace(_scm(2), verify_candidate=verify_candidate),
        verify=VerifyPolicy(commands=("verify",)),
    )
    monkeypatch.setattr(sys.modules[__name__], "_coord_policy", lambda max_parallel=2: policy)

    def fake_verify(self: TicketsEngine, task: StoryTask, cwd: Path) -> VerifyOutcome:
        del self, cwd
        if task.story_key == failing and not task.recut_count:
            return VerifyOutcome(ok=False, reason="breaks beside 1.1", env_fault=env_fault)
        return VerifyOutcome(ok=True)

    monkeypatch.setattr(TicketsEngine, "_verify_integration_candidate", fake_verify)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if n == 5 and "1.2" in spawner.running():
            spawner.complete("1.2")
        _recompleted(spawner, "1.2")
        _recompleted(spawner, "1.1")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=ParallelPolicy(recut_attempts=1, recut_on=recut_on),
    )

    summary = engine.run()

    state = load_state(engine.run_dir)
    verified = [r for r in _kinds(engine, "candidate-verify") if r["story_key"] == failing]
    assert verified[0]["verify_ok"] is False
    moved = verified[0]["target_before"] != verified[0]["dispatch_base"]
    assert moved == (failing == "1.2")
    if recut:
        assert not summary.paused and not summary.crashed, summary.crash_error
        [row] = _kinds(engine, "unit-recut")
        assert (row["story_key"], row["trigger"]) == ("1.2", "verify")
        assert "failed [verify]" in row["reason"]
        assert state.tasks["1.2"].phase == Phase.DONE
        assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.2"]
    else:
        assert summary.paused and not summary.crashed, summary.crash_error
        assert _kinds(engine, "unit-recut") == []
        assert state.tasks[failing].phase == Phase.ESCALATED
        assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]


def test_coordinator_holds_a_dependent_until_its_prerequisite_integrates(project_v7):
    """`1.2` is `after` `1.1` and both read ready to start: while `1.1` is pending
    the ready set holds `1.2` (`admission-held`, `prerequisite-pending`), and it
    is dispatched only once `1.1`'s commit is on the target — its dispatch base
    descends from that commit.
    Ablation (performed): drop the pending-prerequisite filter in `decide_ready`
    and `1.2` is spawned while `1.1` still runs — this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("1.2", after=("1",))),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if "1.2" in spawner.running():
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:3] == [("spawn", "1.1"), ("complete", "1.1"), ("spawn", "1.2")]
    a_sha = spawner.commits["1.1"]
    assert verify.is_ancestor(project_v7.project, a_sha, spawner.request("1.2").base)
    assert spawner.request("1.2").base != spawner.request("1.1").base
    assert _holds(engine, HOLD_PREREQUISITE_PENDING) == ["1.2"]
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


def test_coordinator_integrates_in_dispatch_order_when_completion_is_inverted(project_v7):
    """`1.1` then `1.2` are dispatched and `1.2` finishes first: it is adopted
    (`worker-finished`) but stays BUILT behind the unfinished `1.1`; once `1.1`
    finishes both land, `1.1`'s merge first on the target's first-parent
    history."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    seen_b: list[tuple[Phase | None, bool]] = []
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        engine = holder["engine"]
        if n == 3:
            spawner.complete("1.2")
        if n == 5:
            b = engine.state.tasks.get("1.2")
            seen_b.append(
                (b.phase if b is not None else None, "1.2" in engine.state.integration_queue)
            )
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:4] == [
        ("spawn", "1.1"),
        ("spawn", "1.2"),
        ("complete", "1.2"),
        ("complete", "1.1"),
    ]
    finished = [(e["story_key"], e["outcome"]) for e in _kinds(engine, "worker-finished")]
    assert finished == [("1.2", "built"), ("1.1", "built")]
    # adopted, but held BUILT behind the unfinished lane head
    assert seen_b == [(Phase.BUILT, True)]
    [held] = _kinds(engine, "integration-held")
    assert (held["head_key"], held["waiting"]) == ("1.1", ["1.2"])
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert state.tasks["1.1"].dispatch_seq == 1 and state.tasks["1.2"].dispatch_seq == 2
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


_HARVEST = {
    "origin": "spec-deferred story-1.2-plan.md",
    "title": "Cart rounding drifts on refunds",
    "reason": "refund totals round per line, not per cart",
    "location": "src/cart.py:42",
    "severity": "medium",
    "source_spec": "story-1.2-plan.md",
}


def test_deferred_units_harvest_carry_waits_for_an_earlier_sibling(project_v7):
    """`1.1` then `1.2` are dispatched and `1.2` finishes first, DEFERRED with a
    harvested finding its worker left to the coordinator. While `1.1` still
    builds, the main ledger holds no `1.2` finding and nothing is carried; once
    `1.1` lands, the coordinator carries `1.2`'s harvest in its integration
    lane: `harvest-carried` follows `1.1`'s `unit-merged`, the finding is in the
    main ledger, and the carry commit sits after `1.1`'s merge on the target's
    first-parent history.
    Ablation (performed): drop the carry from the base
    `Engine._settle_deferred_head` -> FAILED (no `harvest-carried` row; the
    finding never reaches the main ledger)."""
    main = project_v7.project
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}
    seen: list[tuple[bool, bool, int]] = []

    def ledger_text() -> str:
        ledger = holder["engine"].paths.deferred_work
        return ledger.read_text(encoding="utf-8") if ledger.exists() else ""

    def on_tick(n: int) -> None:
        engine = holder["engine"]
        if n == 3:
            spawner.complete("1.2", Phase.DEFERRED, harvested_deferrals=[dict(_HARVEST)])
        if n == 5:
            b = engine.state.tasks.get("1.2")
            seen.append(
                (
                    b is not None and b.phase is Phase.DEFERRED,
                    _HARVEST["title"] in ledger_text(),
                    len(_kinds(engine, "harvest-carried")),
                )
            )
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    finished = [(e["story_key"], e["outcome"]) for e in _kinds(engine, "worker-finished")]
    assert finished == [("1.2", "deferred"), ("1.1", "built")]
    # adopted DEFERRED, nothing carried while the earlier sibling builds
    assert seen == [(True, False, 0)]
    kinds = [(e.get("kind"), e.get("story_key")) for e in engine.journal.entries()]
    merged = kinds.index(("unit-merged", "1.1"))
    carried = kinds.index(("harvest-carried", "1.2"))
    assert merged < carried
    assert _HARVEST["title"] in ledger_text()
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == Phase.DONE
    assert state.tasks["1.2"].phase == Phase.DEFERRED
    assert not state.tasks["1.2"].harvest_carry_commit_pending
    chain = git(
        main,
        "log",
        "--first-parent",
        "--reverse",
        "--format=%H %s",
        f"refs/heads/{_target(engine)}",
    ).splitlines()
    carry = [i for i, line in enumerate(chain) if "carry harvested findings from 1.2" in line]
    landed = [
        i
        for i, line in enumerate(chain)
        if verify.is_ancestor(main, spawner.commits["1.1"], line.split()[0])
    ]
    assert carry and landed and landed[0] < carry[0]


def test_candidate_verify_runs_in_a_reserved_slot_past_every_worker(
    project_v7, tmp_path, monkeypatch
):
    """The coordinator's candidate `[verify]` pass, probes included, gets a slot
    pair of its own, one past every worker's (`max_parallel` 2 → `3 3`), so a
    suite partitioning ports by slot never shares one with a worker still
    verifying. Outside the pass the coordinator's own env is back in force.
    Ablation (performed): drop the `install_env_overlay` call from
    `Engine._verify_integration_candidate` and both commands record the process
    env's `- -` — this FAILS; drop its `reset_env_overlay` and the command run
    after the run records `3 3` — this FAILS."""
    record = tmp_path / "slot.txt"
    script = tmp_path / "slot.py"
    script.write_text(
        "import os, sys\n"
        "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
        "    f.write(sys.argv[2] + ' ' + os.environ.get('BMAD_LOOP_SLOT', '-') + ' '"
        " + os.environ.get('BMAD_LOOP_SLOTS', '-') + '\\n')\n",
        encoding="utf-8",
    )

    def command(tag: str) -> str:
        return f'"{sys.executable}" "{script}" "{record}" {tag}'

    policy = dataclasses.replace(
        _policy(),
        scm=dataclasses.replace(_scm(2), verify_candidate="always"),
        verify=VerifyPolicy(commands=(command("verify"),)),
        environment=EnvironmentPolicy(probes=(command("probe"),)),
    )
    monkeypatch.setattr(sys.modules[__name__], "_coord_policy", lambda max_parallel=2: policy)
    monkeypatch.delenv("BMAD_LOOP_SLOT", raising=False)
    monkeypatch.delenv("BMAD_LOOP_SLOTS", raising=False)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.1")
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [e["verify"] for e in _kinds(engine, "candidate-verify")] == ["ran", "ran"]
    lines = record.read_text(encoding="utf-8").splitlines()
    assert lines == ["probe 3 3", "verify 3 3"] * 2
    after = childrun.run_child(command("after"), cwd=tmp_path, timeout=30)
    assert after.returncode == 0
    assert record.read_text(encoding="utf-8").splitlines()[-1] == "after - -"


def test_serial_candidate_verify_carries_no_slot(project_v7, tmp_path, monkeypatch):
    """At `max_parallel` 1 the run does not coordinate, and its candidate pass
    runs on the process env: no reserved slot.
    Ablation (performed): return the reserved pair from
    `TicketsEngine._candidate_verify_env` regardless of `_coordinating` and the
    command records `2 2` — this FAILS."""
    record = tmp_path / "slot.txt"
    script = tmp_path / "slot.py"
    script.write_text(
        "import os, sys\n"
        "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
        "    f.write(os.environ.get('BMAD_LOOP_SLOT', '-') + ' '"
        " + os.environ.get('BMAD_LOOP_SLOTS', '-') + '\\n')\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}" "{record}"'
    policy = dataclasses.replace(
        _policy(),
        scm=dataclasses.replace(_scm(1), verify_candidate="always"),
        verify=VerifyPolicy(commands=(command,)),
    )
    monkeypatch.setattr(sys.modules[__name__], "_coord_policy", lambda max_parallel=2: policy)
    monkeypatch.delenv("BMAD_LOOP_SLOT", raising=False)
    monkeypatch.delenv("BMAD_LOOP_SLOTS", raising=False)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=FakeWorkerSpawner(),
        clock=TickClock(),
        max_parallel=1,
        script=[_builds(project_v7, tree, plan)],
    )
    assert engine._coordinating is False

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [e["verify"] for e in _kinds(engine, "candidate-verify")] == ["ran"]
    assert record.read_text(encoding="utf-8").splitlines()[-1] == "- -"


def test_coordinator_holds_another_epic_while_units_are_pending(project_v7):
    """With an `epic-cart` unit pending, a ready `epic-checkout` ticket is held at
    the epic barrier (`admission-held`, `epic-barrier`) and dispatched only after
    the pending unit has integrated (by the sequential pick at zero pending).
    Ablation (performed): drop the barrier filter in `decide_ready` and the
    `epic-checkout` ticket is spawned beside the pending unit — this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"), ticket_row("2.1", epic="epic-checkout")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if "2.1" in spawner.running():
            spawner.complete("2.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:3] == [("spawn", "1.1"), ("complete", "1.1"), ("spawn", "2.1")]
    assert _holds(engine, HOLD_EPIC_BARRIER) == ["2.1"]
    assert verify.is_ancestor(
        project_v7.project, spawner.commits["1.1"], spawner.request("2.1").base
    )


def test_coordinator_pauses_on_a_worker_that_died_without_an_outcome(project_v7):
    """`1.1` and `1.2` run; `1.2`'s worker dies with no outcome, then `1.1`
    completes. The coordinator admits nothing more (`draining`), integrates
    `1.1` (ahead in dispatch order), then pauses at `worker-drain` naming the
    dead worker run."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.die("1.2")
        if n == 5:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert summary.paused
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    state = load_state(engine.run_dir)
    dead_run = spawner.request("1.2").run_id
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert state.paused_story_key == "1.2"
    assert dead_run in (state.paused_reason or "")
    assert state.tasks["1.1"].phase == Phase.DONE
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert state.workers["1.2"]["state"] == "dead"
    assert state.workers["1.1"]["state"] == "integrated"
    assert ("1.2", "dead") in [
        (e["story_key"], e["outcome"]) for e in _kinds(engine, "worker-finished")
    ]
    assert "1.2" in _holds(engine, "draining")


def test_coordinator_never_engages_at_max_parallel_one(project_v7):
    """The same policy at `max_parallel = 1` is the sequential loop: the spawner is
    never called and the ticket is built in-process by the (mock) dev session and
    lands DONE on the target, as before the coordinator existed."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    spawner = FakeWorkerSpawner()
    clock = TickClock()
    engine, adapter, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=clock,
        max_parallel=1,
        script=[_builds(project_v7, tree, plan)],
    )
    assert engine._coordinating is False

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.requests == [] and clock.ticks == 0
    assert len(adapter.sessions) == 1
    state = load_state(engine.run_dir)
    assert state.finished and state.workers == {}
    assert state.tasks["1.1"].phase == Phase.DONE
    assert _on_target(project_v7, engine, state.tasks["1.1"].commit_sha)
    assert _kinds(engine, "worker-dispatched") == []

    # the contrast: the identical engine at max_parallel = 2 coordinates
    other, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=clock)
    assert other._coordinating is True


def test_coordinator_engages_for_a_chained_child_run(project_v7):
    """A chained initiative child run (`parent_initiative` set, its paths the
    child's) at `max_parallel = 2` coordinates: its ticket is dispatched to a
    worker run through the spawner, never built in-process, and lands DONE on
    the target. Ablation (performed): re-add `not self.state.parent_initiative`
    to `_coordinating` and it reads False, the ticket goes to the in-process dev
    session — this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.1")

    main = project_v7.project
    state = RunState(
        run_id="test-run",
        project=str(main),
        started_at="now",
        initiative=project_v7.initiative,
        initiative_folder=str(project_v7.initiative_folder),
        parent_initiative="initiative-parent",
        target_branch=verify.current_branch(main),
    )
    engine, adapter, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(on_tick), state=state
    )
    assert engine._coordinating is True

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert adapter.sessions == []
    state = load_state(engine.run_dir)
    assert state.finished and state.parent_initiative == "initiative-parent"
    assert state.tasks["1.1"].phase == Phase.DONE
    assert state.workers["1.1"]["state"] == "integrated"
    assert _on_target(project_v7, engine, spawner.commits["1.1"])


def test_coordinator_holds_admission_on_policy_drift(project_v7):
    """The config digest drifts after the first dispatch: no second worker is
    admitted (`admission-held`, `policy-drift`), the running one is still
    integrated, then the run pauses at `worker-drain`.
    Ablation (performed): make `_config_drifted` return False and `1.2` is
    dispatched — this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    digest = Digest("")

    def drift(req: WorkerSpawnRequest) -> None:
        del req
        digest.value = "drifted"

    spawner = FakeWorkerSpawner(on_spawn=drift)

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        for key in spawner.running():  # under the ablation: let it finish
            if key != "1.1":
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(on_tick), digest=digest
    )
    assert digest() == engine.state.trusted_config_digest == ""

    summary = engine.run()

    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert _holds(engine, HOLD_POLICY_DRIFT) == [None]
    assert summary.paused
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert "config digest mismatch" in (state.paused_reason or "")
    assert state.tasks["1.1"].phase == Phase.DONE
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert "1.2" not in state.tasks


def test_admission_held_carries_cause_stage_and_detail_only_when_given(project_v7):
    """`_note_hold` journals `admission-held` once per (ticket, reason), with
    `cause`, `stage` and `detail` present only on the holds that supply them.
    Ablation (performed): write the fields unconditionally (None when not
    given) — the plain hold carries them and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )

    engine._note_hold("", HOLD_POLICY_DRIFT)
    engine._note_hold("1.1", HOLD_PICK_HALT, cause="hitl")
    engine._note_hold("1.2", HOLD_PICK_PAUSE, stage=PAUSE_SPEC_APPROVAL)
    engine._note_hold("1.3", HOLD_PICK_PAUSE, stage=PAUSE_STORY_GATE, detail="gated by DW-1")
    engine._note_hold("1.1", HOLD_PICK_HALT, cause="hitl")

    rows = [
        {k: v for k, v in e.items() if k in ("story_key", "reason", "cause", "stage", "detail")}
        for e in _kinds(engine, "admission-held")
    ]
    assert rows == [
        {"story_key": None, "reason": HOLD_POLICY_DRIFT},
        {"story_key": "1.1", "reason": HOLD_PICK_HALT, "cause": "hitl"},
        {"story_key": "1.2", "reason": HOLD_PICK_PAUSE, "stage": PAUSE_SPEC_APPROVAL},
        {
            "story_key": "1.3",
            "reason": HOLD_PICK_PAUSE,
            "stage": PAUSE_STORY_GATE,
            "detail": "gated by DW-1",
        },
    ]


# (journal kind of the gate's pause row, notify title, pause stage)
_QUIET_GATES = {
    "pick": ("ticket-pick-halt", "tickets run paused: tree-fault", PAUSE_TICKET_TREE),
    "gated": ("story-gated", "story gated: 1.2", PAUSE_STORY_GATE),
    "v6": ("story-gate-unreadable", "story gated: 1.2", PAUSE_STORY_GATE),
}


@pytest.mark.parametrize("gate", sorted(_QUIET_GATES))
def test_admission_holds_a_pick_time_gate_quietly_until_nothing_is_pending(
    project_v7, monkeypatch, gate
):
    """`1.1` runs while a pick-time gate refuses the ready `1.2`: a `find` fault
    (`pick`, through `_pause_ticket_pick`), an open ledger `gate: 1.2`
    (`gated`, the base story gate) or v6 claims that turn unreadable once `1.1`
    has spawned (`v6`, the tickets story gate). While `1.1` is pending, every
    admission round re-asks `1.2`, yet the gate journals no pause row and sends
    no notice; one `admission-held` `pick-pause` row carries its stage and
    reason. Once `1.1` lands, the sequential pick meets the same gate and pauses
    on `1.2` with exactly one pause row and one notice, as before.
    Ablation (performed): drop the `_quiet_pause_probe` wrapper in `_admit` —
    the pending phase journals the pause row and notifies every round, and this
    FAILS for every gate."""
    kind, title, stage = _QUIET_GATES[gate]
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "bmad_loop.gates.notify", lambda _p, _r, t, msg, **_k: sent.append((t, msg))
    )
    if gate == "v6":
        _v6_keys(project_v7, e1_2="3-2-invite-link")
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    if gate == "pick":
        del tree.finds["1.2"]  # `find 1.2` raises: a tree-fault pick pause
    armed = {"v6": False}
    real_read = tickets_engine_mod.read_v6_key_entries

    def read_v6(folder):
        if armed["v6"]:
            raise TicketsV6KeyUnreadable(Path(folder), "torn")
        return real_read(folder)

    monkeypatch.setattr(tickets_engine_mod, "read_v6_key_entries", read_v6)

    def on_spawn(req: WorkerSpawnRequest) -> None:
        if req.unit == "1.1" and gate == "v6":
            armed["v6"] = True

    spawner = FakeWorkerSpawner(on_spawn=on_spawn)
    pending: dict[str, Any] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            pending["rows"] = _kinds(engine, kind)
            pending["sent"] = list(sent)
            pending["holds"] = [
                e for e in _kinds(engine, "admission-held") if e["reason"] == HOLD_PICK_PAUSE
            ]
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    if gate in ("gated", "v6"):
        _gate_ledger(engine, project_v7, "gate: 1.2" if gate == "gated" else "gate: 3-2")

    summary = engine.run()

    # pending phase: held, quietly
    assert pending["rows"] == [] and pending["sent"] == []
    assert [(h["story_key"], h.get("stage")) for h in pending["holds"]] == [("1.2", stage)]
    assert pending["holds"][0].get("detail")
    # nothing pending: the real pause, journaled and notified once
    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1"]
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (stage, "1.2")
    assert state.tasks["1.1"].phase == Phase.DONE
    assert len(_kinds(engine, kind)) == 1
    gate_sent = [(t, msg) for t, msg in sent if t != "bmad-loop run finished"]
    assert [t for t, _ in gate_sent] == [title]
    assert pending["holds"][0]["detail"] == state.paused_reason == gate_sent[0][1]
    assert engine._quiet_pauses is False


def test_a_refined_plan_checkpoint_halt_drains_running_workers_then_pauses(project_v7):
    """`1.1` runs while the next ready ticket `1.2` is a refined, unapproved plan
    checkpoint: admission stops at that halt instead of passing over it, so `1.3`
    behind it never spawns. While `1.1` is pending the halt is journaled once as
    an `admission-held` `pick-halt` row for `1.2` (cause `plan-checkpoint`), with
    no pause; once `1.1` lands, the sequential pick meets the same halt and the run
    pauses at `plan-checkpoint` on `1.2`, naming the story file to approve.
    Ablation (performed): make `decide_ready` treat a halt as skip-and-continue —
    `1.3` spawns while `1.1` runs and this FAILS."""
    row = ticket_row("1.2", refined=True, plan_checkpoint=True, file="story-cart-model.md")
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), row, ticket_row("1.3")))
    story_file = tree.finds["1.2"].story_file
    assert story_file is not None
    spawner = FakeWorkerSpawner()
    pending: dict[str, Any] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            pending["spawned"] = [r.unit for r in spawner.requests]
            pending["holds"] = [
                e for e in _kinds(engine, "admission-held") if e["reason"] == HOLD_PICK_HALT
            ]
            pending["halts"] = list(_kinds(engine, "ticket-pick-halt"))
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(on_tick), max_parallel=3
    )

    summary = engine.run()

    # pending phase: only `1.1` spawned, the halt held quietly
    assert pending["spawned"] == ["1.1"]
    assert [(h["story_key"], h.get("cause")) for h in pending["holds"]] == [
        ("1.2", "plan-checkpoint")
    ]
    assert pending["halts"] == []
    # nothing pending: `1.1` landed, then the real pause on `1.2`
    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1"]
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == Phase.DONE
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_PLAN_CHECKPOINT, "1.2")
    assert (state.paused_reason or "").startswith(f"approve story file {story_file} ")
    [halt] = _kinds(engine, "ticket-pick-halt")
    assert (halt["ref"], halt["cause"]) == ("1.2", "plan-checkpoint")
    assert "1.3" not in state.tasks


def test_quiet_pause_probe_resets_the_flag_when_an_exception_escapes(project_v7):
    """The probe turns `_quiet_pauses` on only inside its block and always back
    off: a `RunStopped` (or any non-`RunPaused` exception) escaping it leaves the
    sequential path's gates loud. Ablation (performed): reset the flag after the
    `yield` instead of in a `finally` — the flag stays True and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    assert engine._quiet_pauses is False
    inside: list[bool] = []

    with pytest.raises(RunStopped):
        with engine._quiet_pause_probe():
            inside.append(engine._quiet_pauses)
            raise RunStopped()

    assert inside == [True]
    assert engine._quiet_pauses is False


def test_coordinator_rechecks_policy_drift_between_dispatches_of_one_round(project_v7):
    """At `max_parallel = 3` with `1.1` running, one admission round readies
    `1.2` and `1.3`; spawning `1.2` drifts the config digest. `1.3` is neither
    spawned nor recorded as a worker (nor registered as a task): the digest is
    probed again before each dispatch of the round. `1.1` and `1.2` still land
    and the run pauses at `worker-drain` on the drift.
    Ablation (performed): drop the per-dispatch probe in `_admit` and `1.3` is
    spawned in the same round — this FAILS."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    digest = Digest("")

    def drift(req: WorkerSpawnRequest) -> None:
        if req.unit == "1.2":
            digest.value = "drifted"

    spawner = FakeWorkerSpawner(on_spawn=drift)

    def on_tick(n: int) -> None:
        if n >= 3:
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        digest=digest,
        max_parallel=3,
    )

    summary = engine.run()

    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    assert summary.paused
    state = load_state(engine.run_dir)
    assert "1.3" not in state.workers
    assert "1.3" not in state.tasks
    assert _holds(engine, HOLD_POLICY_DRIFT) == [None]
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert "config digest mismatch" in (state.paused_reason or "")
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE


def test_a_graceful_stop_after_a_mid_round_drift_still_pauses_on_the_drift(project_v7):
    """At `max_parallel = 3` with `1.1` running, spawning `1.2` drifts the config
    digest and a graceful stop is lodged before the next tick. The round's
    probe before `1.3` records the `policy-drift` drain at once, so the tick-head
    stop check only notes the stop (`drain-stop-noted`): the run pauses at
    `worker-drain` on the drift instead of stopping gracefully.
    Ablation (performed): drop the drain the per-dispatch probe in `_admit`
    records (only `break`) — the stop becomes a `stop` drain first, the drift is
    never recorded, the run stops and this FAILS."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    digest = Digest("")
    holder: dict[str, TicketsEngine] = {}

    def drift(req: WorkerSpawnRequest) -> None:
        if req.unit == "1.2":
            digest.value = "drifted"
            _lodge(holder["engine"], "graceful")

    spawner = FakeWorkerSpawner(on_spawn=drift)

    def on_tick(n: int) -> None:
        if n >= 3:
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(on_tick),
        digest=digest,
        max_parallel=3,
    )
    holder["engine"] = engine

    summary = engine.run()

    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    assert summary.paused
    [started] = _kinds(engine, "drain-started")
    assert started["reason"] == "policy-drift"
    assert [e["reason"] for e in _kinds(engine, "drain-stop-noted")] == ["policy-drift"]
    state = load_state(engine.run_dir)
    assert not state.stopped
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert "config digest mismatch" in (state.paused_reason or "")
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE


# ------------------------------------------------------- drain / stop / resume


def _lodge(engine: TicketsEngine, mode: str) -> None:
    """Drop a stop request the way `bmad-loop stop [--graceful]` would."""
    (engine.run_dir / STOP_REQUEST_FILE).write_text(
        f'{{"requested_at": "2026-12-04T00:00:00", "mode": "{mode}"}}', encoding="utf-8"
    )


def _resumed(engine: TicketsEngine) -> RunState:
    """The engine's persisted state as `bmad-loop resume` hands it to a new
    engine: pause and stop cleared."""
    state = load_state(engine.run_dir)
    state.paused_reason = state.paused_stage = state.paused_story_key = None
    state.paused_reset_at = state.paused_limit_class = None
    state.stopped = False
    return state


def test_drain_lets_siblings_finish_then_pauses_on_the_paused_worker(project_v7):
    """`1.1` and `1.2` run; `1.1`'s worker pauses on an escalation. Nothing more
    is admitted (`1.3` never spawns, though a slot is free), `1.2` runs to its
    built boundary and is adopted and persisted, and stays BUILT behind the
    paused head; only then does the run pause, once, at `worker-drain` naming
    `1.1`'s worker run and its `resolve` remedy.
    Ablation (performed): settle the drain as soon as it stands (drop the
    `not running` wait in `_coordinate`) — the run pauses before `1.2` is
    adopted and this FAILS."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.pause("1.1", "CRITICAL: the spec contradicts itself")
        if n == 6:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert summary.paused
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    a_run = spawner.request("1.1").run_id
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert state.paused_story_key == "1.1"
    assert a_run in (state.paused_reason or "")
    assert f"bmad-loop resolve {a_run}" in (state.paused_reason or "")
    assert state.workers["1.1"]["state"] == "paused"
    assert state.workers["1.2"]["state"] == "built"
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert state.integration_queue == ["1.1", "1.2"]
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    assert len(_kinds(engine, "run-paused")) == 1
    [started] = _kinds(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("pause", "1.1")


def test_usage_limited_workers_pause_the_run_once(project_v7):
    """Both workers pause on usage limits: the first starts a `usage-limit`
    drain, the second merges into it (the latch), and the run pauses exactly
    once with the first worker's reset facts and a usage-limit reason."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.pause(
                "1.1",
                f"{USAGE_LIMIT_REASON_PREFIX}dev session parked (5-hour limit)",
                usage=("2026-12-04T05:00:00+00:00", "five-hour"),
            )
        if n == 5:
            spawner.pause(
                "1.2",
                f"{USAGE_LIMIT_REASON_PREFIX}dev session parked (weekly limit)",
                usage=("2026-12-10T00:00:00+00:00", "weekly"),
            )

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert summary.paused
    assert len(_kinds(engine, "run-paused")) == 1
    [started] = _kinds(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("usage-limit", "1.1")
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert (state.paused_reason or "").startswith(USAGE_LIMIT_REASON_PREFIX)
    assert state.paused_reset_at == "2026-12-04T05:00:00+00:00"
    assert state.paused_limit_class == "five-hour"
    assert {state.workers[k]["state"] for k in ("1.1", "1.2")} == {"paused"}


def test_lane_pause_waits_for_running_workers(project_v7):
    """`1.1` is built while `1.2` still runs, and the lane's step for `1.1`
    pauses (an integration escalation). The pause becomes a drain: the run
    waits for `1.2` to be adopted, then re-raises the lane's pause verbatim —
    stage `escalation`, key `1.1`."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if n == 6:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    real_step = engine._integration_lane_step
    raised: list[str] = []

    def step(built=None, *, limit=None):
        queue = engine.state.integration_queue
        head = engine.state.tasks.get(queue[0]) if queue else None
        if not raised and head is not None and head.story_key == "1.1":
            if head.phase is Phase.BUILT:
                raised.append("1.1")
                raise RunPaused("boom", PAUSE_ESCALATION, "1.1")
        return real_step(built, limit=limit)

    engine._integration_lane_step = step  # type: ignore[method-assign]

    summary = engine.run()

    assert summary.paused and raised == ["1.1"]
    state = load_state(engine.run_dir)
    assert (state.paused_reason, state.paused_stage, state.paused_story_key) == (
        "boom",
        PAUSE_ESCALATION,
        "1.1",
    )
    assert state.workers["1.2"]["state"] == "built"
    assert state.tasks["1.2"].phase == Phase.BUILT
    [started] = _kinds(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("pause", "1.1")
    [lane] = _kinds(engine, "drain-lane-paused")
    assert (lane["stage"], lane["story_key"]) == (PAUSE_ESCALATION, "1.1")
    assert len(_kinds(engine, "run-paused")) == 1


def _escalate_in_lane(engine: TicketsEngine, key: str) -> list[str]:
    """Make the lane's merge-back of ``key`` escalate once, as a real one does:
    the task goes ESCALATED (saved) and a `RunPaused` at ``escalation`` leaves
    the entry queued, so the next unfrozen step retires it as terminal and moves
    on. Returns the list the escalation is recorded in."""
    real_step = engine._integration_lane_step
    raised: list[str] = []

    def step(built=None, *, limit=None):
        queue = engine.state.integration_queue
        head = engine.state.tasks.get(queue[0]) if queue else None
        if not raised and head is not None and head.story_key == key:
            if head.phase is Phase.BUILT:
                raised.append(key)
                head.phase = Phase.ESCALATED
                engine._save()
                raise RunPaused(f"merge-back of {key} escalated", PAUSE_ESCALATION, key)
        return real_step(built, limit=limit)

    engine._integration_lane_step = step  # type: ignore[method-assign]
    return raised


def _usage_pause(spawner: FakeWorkerSpawner, key: str) -> None:
    """Pause ``key``'s worker on a usage limit as a real one does: the session's
    usage-limit reason through `_escalate_session`, so the worker run is paused
    at ``escalation`` with its task ESCALATED and the reset facts recorded."""
    spawner.pause(
        key,
        f"{USAGE_LIMIT_REASON_PREFIX}dev session parked (5-hour limit)",
        usage=("2026-12-04T05:00:00+00:00", "five-hour"),
    )


def test_lane_pause_under_a_usage_limit_drain_freezes_the_lane(project_v7):
    """`1.3`'s worker pauses on a usage limit (a `usage-limit` drain) while `1.4`
    still runs; then `1.1` and `1.2` are built and `1.1`'s merge-back escalates.
    The lane pause is recorded on the standing drain, so the lane freezes:
    `1.2` is not merged while `1.4` runs, nor after. The run settles into
    `1.1`'s escalation (stage and key), still naming `1.3`'s usage-limited
    worker run, with no usage-limit facts on the pause (an `--at-reset` resume
    must never run over an escalation); the drain keeps its first cause and
    reset facts.
    Ablation (performed): drop `_step_lane`'s lane-pause freeze, or have
    `merge_drain` keep the standing drain whole on a tie (dropping the lane
    pause) — `1.2` is merged onto the target and this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=tuple(ticket_row(k) for k in ("1.1", "1.2", "1.3", "1.4")),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            _usage_pause(spawner, "1.3")
        if n == 5:
            spawner.complete("1.2")
            spawner.complete("1.1")
        if n == 9:
            spawner.complete("1.4")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(on_tick), max_parallel=4
    )
    raised = _escalate_in_lane(engine, "1.1")

    summary = engine.run()

    assert summary.paused and raised == ["1.1"]
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3", "1.4"]
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_ESCALATION, "1.1")
    reason = state.paused_reason or ""
    assert reason.startswith("merge-back of 1.1 escalated; also: ")
    assert spawner.request("1.3").run_id in reason
    assert state.paused_reset_at is None and state.paused_limit_class is None
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    assert state.workers["1.4"]["state"] == "built"
    assert state.draining is not None
    drain = Drain.from_dict(state.draining)
    assert (drain.reason, drain.trigger_unit) == ("usage-limit", "1.3")
    assert drain.reset_at == "2026-12-04T05:00:00+00:00"
    assert drain.lane is not None and drain.lane.story_key == "1.1"
    assert len(_kinds(engine, "run-paused")) == 1


def test_lane_pause_after_the_last_worker_settles_the_standing_drain(project_v7):
    """`1.2`'s worker pauses on a usage limit; then the last running worker,
    `1.1`, is built and its merge-back escalates with nothing left running. The
    lane pause still goes through the standing drain, which settles at once:
    the pause is `1.1`'s escalation and its reason still names `1.2`'s
    usage-limited worker run and its remedy, which a bare re-raise dropped.
    Ablation (performed): re-raise whenever no worker runs (ignore the standing
    drain) — `1.2`'s run is missing from the reason and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            _usage_pause(spawner, "1.2")
        if n == 5:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    raised = _escalate_in_lane(engine, "1.1")

    summary = engine.run()

    assert summary.paused and raised == ["1.1"]
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_ESCALATION, "1.1")
    b_run = spawner.request("1.2").run_id
    assert f"worker run {b_run} for 1.2 paused: {USAGE_LIMIT_REASON_PREFIX}" in (
        state.paused_reason or ""
    )
    # a usage-limited worker pauses as an escalation (`_escalate_session`): its
    # own run is resolved, a parent resume would leave it paused
    assert f"bmad-loop resolve {b_run}" in (state.paused_reason or "")
    assert state.paused_reset_at is None
    assert state.draining is not None
    drain = Drain.from_dict(state.draining)
    assert (drain.reason, drain.reset_at) == ("usage-limit", "2026-12-04T05:00:00+00:00")
    assert len(_kinds(engine, "run-paused")) == 1


@pytest.mark.parametrize(
    "drain",
    [
        Drain("pause", "1.1"),
        Drain("policy-drift", "", pause_reason="policy changed"),
    ],
    ids=["pause", "policy-drift"],
)
def test_graceful_stop_with_nothing_pending_never_ends_a_standing_pause_drain(project_v7, drain):
    """A graceful stop that lands once nothing is pending (no worker running, the
    lane empty) but a pause drain stands is only noted: the run still pauses
    as the drain settles, and the stop never ends it `stopped`.
    Ablation (performed): check for pending work before the standing drain
    (the old order) — `RunStopped` is raised and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    engine.run_dir.mkdir(parents=True, exist_ok=True)
    engine.state.draining = drain.to_dict()
    assert not engine._pending_work()
    _lodge(engine, "graceful")

    engine._check_stop_while_coordinating()

    [noted] = _kinds(engine, "drain-stop-noted")
    assert noted["reason"] == drain.reason
    assert engine._drain() == drain
    assert not (engine.run_dir / STOP_REQUEST_FILE).exists()
    with pytest.raises(RunPaused) as paused:
        engine._settle_drain(drain)
    assert paused.value.stage == PAUSE_WORKER_DRAIN


def test_graceful_stop_skips_the_done_checkpoint_of_a_unit_landed_under_it(project_v7):
    """`1.1` (done_checkpoint) and `1.2` run, `1.3` is still eligible, and a
    graceful stop lands: the coordinator consumes it into a `stop` drain. When
    `1.1` lands, its done_checkpoint is skipped as a sequential run's is before a
    graceful stop (`checkpoint-skip-last`, reason `graceful-stop`), and the run
    ends `stopped`, not paused at the story checkpoint.
    Ablation (performed): drop the stop-drain arm of `_graceful_stop_pending` —
    the run pauses at `story-checkpoint` and this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(
            ticket_row("1.1", done_checkpoint=True),
            ticket_row("1.2"),
            ticket_row("1.3"),
        ),
    )
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            _lodge(holder["engine"], "graceful")
        if n == 5:
            spawner.complete("1.1")
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    state = load_state(engine.run_dir)
    assert state.stopped and state.paused_stage is None
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert _on_target(project_v7, engine, spawner.commits["1.2"])
    skips = _kinds(engine, "checkpoint-skip-last")
    assert [(e["story_key"], e.get("reason")) for e in skips] == [("1.1", "graceful-stop")]
    assert _kinds(engine, "checkpoint-pause") == []


@pytest.mark.parametrize("b_escalates", [True, False], ids=["b-escalates", "b-clean"])
def test_done_checkpoint_pauses_before_the_next_head_integrates(project_v7, b_escalates):
    """`1.1` (done_checkpoint) and `1.2` are built in the same tick, `1.3` still
    eligible. The lane retires one head at a time and runs `_after_story` for
    it first, so `1.1`'s story-checkpoint pause lands before `1.2` is merged:
    `1.2` stays BUILT and queued whether its merge-back would escalate (the
    checkpoint is never lost to its pause) or land cleanly.
    Ablation (performed): step the lane unbounded in `_drain_lane` — with
    `b-escalates` the run pauses on `1.2`'s escalation and `1.1`'s checkpoint is
    skipped, with `b-clean` `1.2` is merged first; both FAIL."""
    tree = _tree(
        project_v7,
        ready_to_start=(
            ticket_row("1.1", done_checkpoint=True),
            ticket_row("1.2"),
            ticket_row("1.3"),
        ),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.2")
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    raised = _escalate_in_lane(engine, "1.2") if b_escalates else []

    summary = engine.run()

    assert summary.paused and raised == []
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_STORY_CHECKPOINT, "1.1")
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert state.integration_queue == ["1.2"]
    assert [e["story_key"] for e in _kinds(engine, "checkpoint-pause")] == ["1.1"]


@pytest.mark.parametrize("bound", ["schedule-dry", "max-stories"])
def test_done_checkpoint_pauses_while_a_dispatched_unit_has_still_to_land(project_v7, bound):
    """`1.1` (done_checkpoint) and `1.2` are both dispatched, so when `1.1` lands
    no further ticket will dispatch: with `schedule-dry` none is eligible (the
    pick skips `1.2` as touched), with `max-stories` the cap of 2 is reached
    while `1.3` is still eligible. `1.2` still has to land after `1.1`, so
    `1.1`'s done_checkpoint is not the run's last and still pauses (recorded on
    a drain while `1.2` builds): `1.2` stays BUILT and queued, off the target.
    Ablation (performed): drop the `_units_left_to_land` term of `_after_story`
    — `1.1`'s checkpoint is skipped (`checkpoint-skip-last`), `1.2` integrates
    without the review and this FAILS for both bounds."""
    rows = [ticket_row("1.1", done_checkpoint=True), ticket_row("1.2")]
    if bound == "max-stories":
        rows.append(ticket_row("1.3"))
    tree = _tree(project_v7, ready_to_start=tuple(rows))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if n == 6:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    if bound == "max-stories":
        engine.max_stories = 2

    summary = engine.run()

    assert summary.paused, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_STORY_CHECKPOINT, "1.1")
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert state.integration_queue == ["1.2"]
    assert [e["story_key"] for e in _kinds(engine, "checkpoint-pause")] == ["1.1"]
    assert _kinds(engine, "checkpoint-skip-last") == []


@pytest.mark.parametrize("bound", ["schedule-dry", "max-stories"])
def test_done_checkpoint_of_the_last_unit_to_land_is_skipped(project_v7, bound):
    """The converse: `1.1` and `1.2` (done_checkpoint) are dispatched and `1.2`
    lands last, with no further ticket to dispatch (none eligible, or the cap
    of 2 reached with `1.3` still eligible). Nothing is left to land after it,
    so its done_checkpoint is skipped (`checkpoint-skip-last`) and the run
    ends without pausing, as a sequential run's last story does."""
    rows = [ticket_row("1.1"), ticket_row("1.2", done_checkpoint=True)]
    if bound == "max-stories":
        rows.append(ticket_row("1.3"))
    tree = _tree(project_v7, ready_to_start=tuple(rows))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    if bound == "max-stories":
        engine.max_stories = 2

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    assert _on_target(project_v7, engine, spawner.commits["1.2"])
    assert [e["story_key"] for e in _kinds(engine, "checkpoint-skip-last")] == ["1.2"]
    assert _kinds(engine, "checkpoint-pause") == []


def test_a_late_graceful_stop_under_a_pause_drain_keeps_the_done_checkpoint(project_v7):
    """`1.2`'s worker pauses (a `pause` drain) while `1.1` (done_checkpoint)
    builds; a graceful stop is lodged after the tick-head stop check, just
    before the lane lands `1.1`. Under the standing pause drain that stop is
    only noted and the run pauses, so it is no reason to skip `1.1`'s review:
    the checkpoint pauses (re-raised as the drain settles, still naming `1.2`'s
    worker run) and no `checkpoint-skip-last` is journaled.
    Ablation (performed): read the lodged request file before the standing
    drain in `_graceful_stop_pending` — `1.1`'s checkpoint is skipped (reason
    `graceful-stop`), the run pauses at `worker-drain` and this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(
            ticket_row("1.1", done_checkpoint=True),
            ticket_row("1.2"),
            ticket_row("1.3"),
        ),
    )
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.pause("1.2", "CRITICAL: the spec contradicts itself")
        if n == 5:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    real_step = engine._integration_lane_step
    lodged: list[str] = []

    def step(built=None, *, limit=None):
        queue = engine.state.integration_queue
        head = engine.state.tasks.get(queue[0]) if queue else None
        if not lodged and head is not None and head.phase is Phase.BUILT:
            assert engine._drain() is not None
            lodged.append(head.story_key)
            _lodge(engine, "graceful")
        return real_step(built, limit=limit)

    engine._integration_lane_step = step  # type: ignore[method-assign]

    summary = engine.run()

    assert summary.paused and lodged == ["1.1"], summary.crash_error
    state = load_state(engine.run_dir)
    assert not state.stopped
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_STORY_CHECKPOINT, "1.1")
    assert spawner.request("1.2").run_id in (state.paused_reason or "")
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert [e["story_key"] for e in _kinds(engine, "checkpoint-pause")] == ["1.1"]
    assert _kinds(engine, "checkpoint-skip-last") == []


def test_graceful_stop_drains_and_integrates_running_workers(project_v7):
    """A graceful stop while two workers run stops no worker: both finish, are
    adopted and integrated, nothing more is admitted, and the run ends
    `stopped`."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            _lodge(holder["engine"], "graceful")
        if n == 5:
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.stops == []
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    state = load_state(engine.run_dir)
    assert state.stopped and not state.finished
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert _on_target(project_v7, engine, spawner.commits["1.1"])
    assert _on_target(project_v7, engine, spawner.commits["1.2"])
    assert [e["reason"] for e in _kinds(engine, "drain-started")] == ["stop"]


def test_hard_stop_reaches_every_worker(project_v7):
    """A hard stop with two workers running stops both worker runs through the
    spawner (`worker-stop` twice, records `stopped`) before the run stops."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        if n == 3:
            _lodge(holder["engine"], "hard")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    engine.run()

    runs_of = {r.unit: runs.run_dir_for(project_v7.project, r.run_id) for r in spawner.requests}
    assert sorted(spawner.stops) == sorted(runs_of.values())
    stops = _kinds(engine, "worker-stop")
    assert sorted((e["story_key"], e["outcome"]) for e in stops) == [
        ("1.1", "stopped"),
        ("1.2", "stopped"),
    ]
    state = load_state(engine.run_dir)
    assert state.stopped
    assert {state.workers[k]["state"] for k in ("1.1", "1.2")} == {"stopped"}


def test_resume_readopts_live_workers_and_redispatches_dead_ones(project_v7):
    """A coordinator hard-stopped with three workers is resumed by a fresh engine
    over its persisted state (a stale drain on disk). `1.1`'s worker still runs:
    re-adopted, never re-spawned. `1.2`'s is a composed, stopped run: resumed in
    place (`worker-redispatched`, `resume`). `1.3`'s was never composed: spawned
    fresh under a new run id in its old slot, dispatch order and base. The stale
    drain is cleared and every unit lands."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(first_tick), max_parallel=3
    )
    holder["engine"] = first
    first.run()
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2", "1.3"]
    before = load_state(first.run_dir)
    assert {r["state"] for r in before.workers.values()} == {"stopped"}

    old = {r.unit: r for r in spawner.requests}
    # 1.1's worker is still alive; 1.2's run was composed and stopped; 1.3's
    # never got as far as writing a state.json.
    spawner.forced[old["1.1"].run_id] = "alive"
    w2 = runs.run_dir_for(project_v7.project, old["1.2"].run_id)
    w2.mkdir(parents=True, exist_ok=True)
    save_state(
        w2,
        RunState(
            run_id=old["1.2"].run_id,
            project=str(project_v7.project),
            started_at="now",
            source="tickets",
            worker_of=before.run_id,
            worker_slot=old["1.2"].slot,
            worker_slots=3,
            worker_base=old["1.2"].base,
            stopped=True,
            tasks={"1.2": StoryTask(story_key="1.2", epic=0)},
        ),
    )
    assert not runs.is_run(runs.run_dir_for(project_v7.project, old["1.3"].run_id))
    state = _resumed(first)
    state.draining = {"reason": "pause", "trigger_unit": "1.2"}
    old_seq3 = before.workers["1.3"]["dispatch_seq"]

    def resumed_tick(n: int) -> None:
        if n == 2:  # the live (re-adopted) worker finishes on its own
            spawner.complete("1.1")
        for key in ("1.2", "1.3"):
            if key in spawner.running() and key not in spawner.commits:
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(resumed_tick),
        max_parallel=3,
        state=state,
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    assert readopted == [("1.1", "alive")]
    assert [r.unit for r in spawner.requests].count("1.1") == 1
    redispatched = [(e["story_key"], e["mode"]) for e in _kinds(engine, "worker-redispatched")]
    assert redispatched == [("1.2", "resume"), ("1.3", "fresh")]
    assert [(r[1], r[3]) for r in spawner.resumes] == [(old["1.2"].run_id, old["1.2"].slot)]
    fresh = spawner.request("1.3")
    assert fresh.run_id != old["1.3"].run_id
    assert (fresh.slot, fresh.base) == (old["1.3"].slot, old["1.3"].base)
    assert [e["reason"] for e in _kinds(engine, "drain-cleared")] == ["pause"]
    final = load_state(engine.run_dir)
    assert final.draining is None and final.finished
    assert final.workers["1.3"]["run_id"] == fresh.run_id
    assert final.workers["1.3"]["dispatch_seq"] == old_seq3
    assert {final.tasks[k].phase for k in ("1.1", "1.2", "1.3")} == {Phase.DONE}


def _hard_stopped_with_one_worker(
    layout: V7Layout, tree: FakeTicketTree, spawner: FakeWorkerSpawner
) -> tuple[TicketsEngine, WorkerSpawnRequest]:
    """A coordinator hard-stopped with `1.1`'s worker spawned (record
    ``stopped``, its fake process stopped)."""
    holder: dict[str, TicketsEngine] = {}

    def on_tick(n: int) -> None:
        if n == 2:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(layout, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = first
    first.run()
    return first, spawner.request("1.1")


def test_resume_keeps_waiting_on_a_worker_that_has_not_published_its_pid(project_v7, monkeypatch):
    """DW-667: a resumed coordinator re-adopts `1.1`'s worker whose run reads
    dead (no pid file yet: it is still composing) while the pid its record names
    is alive — `worker-readopted` ``unknown``. The first poll, in the same tick,
    must read it the same way: no ``dead`` record, no worker-drain pause. Once
    that process exits with its unit built, the poll reads it dead and adopts it.
    Ablation (performed): call `self._worker_spawner.liveness` directly in
    `_poll_workers` (no `_worker_liveness`) — the first poll records the worker
    dead, the run pauses at worker-drain, and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    first, req = _hard_stopped_with_one_worker(project_v7, tree, spawner)
    worker_dir = runs.run_dir_for(project_v7.project, req.run_id)
    assert not (worker_dir / runs.PID_FILE).exists()
    pid = load_state(first.run_dir).workers["1.1"]["pid"]
    assert pid
    alive = {pid}
    probed: list[int] = []

    def recorded(p: int, identity: float | None) -> bool:
        del identity
        probed.append(p)
        return p in alive

    monkeypatch.setattr("bmad_loop.coordinator_io._recorded_pid_alive", recorded)
    spawner.forced[req.run_id] = "dead"

    def resumed_tick(n: int) -> None:
        if n <= 2:
            state = load_state(holder["engine"].run_dir)
            assert state.workers["1.1"]["state"] == "running", n
        if n == 2:
            alive.clear()  # the recorded process exits, its unit built
            spawner.complete("1.1")

    holder: dict[str, TicketsEngine] = {}
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )
    holder["engine"] = engine

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    assert readopted == [("1.1", "unknown")]
    assert not _kinds(engine, "worker-redispatched") and not spawner.resumes
    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert probed and set(probed) == {pid}
    final = load_state(engine.run_dir)
    assert final.finished and final.tasks["1.1"].phase == Phase.DONE


def _resumed_after_an_unrecorded_launch(
    layout: V7Layout, tree: FakeTicketTree, spawner: FakeWorkerSpawner
) -> tuple[RunState, WorkerSpawnRequest]:
    """A coordinator that died between `1.1`'s worker spawn and the save of its
    pid: the record is ``running`` with no pid, and its run reads dead (it has
    published no pid file). Returns the state a resume hands the next engine."""
    first, req = _hard_stopped_with_one_worker(layout, tree, spawner)
    state = _resumed(first)
    state.workers["1.1"] = {
        **state.workers["1.1"],
        "state": "running",
        "pid": 0,
        "pid_identity": None,
    }
    spawner.forced[req.run_id] = "dead"
    return state, req


def test_resume_fences_an_unrecorded_launch_before_it_redispatches(project_v7):
    """A launch whose pid was never saved left no trace yet (no run dir): the
    resume claims its run id first, so that launch, if it is still starting,
    can never compose it (its composer refuses the run id), and only then spawns
    `1.1` fresh under a new run id.
    Ablation (performed): drop the `_fence_unrecorded_launch` call in
    `_readopt_workers` — the old run id stays open to the launch and this FAILS."""
    from bmad_loop import coordinator_io, runsetup

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    state, req = _resumed_after_an_unrecorded_launch(project_v7, tree, spawner)
    old_dir = runs.run_dir_for(project_v7.project, req.run_id)
    assert not old_dir.exists()

    def resumed_tick(n: int) -> None:
        del n
        if "1.1" in spawner.running() and "1.1" not in spawner.commits:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=state
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    redispatched = [(e["story_key"], e["mode"]) for e in _kinds(engine, "worker-redispatched")]
    assert redispatched == [("1.1", "fresh")]
    assert spawner.request("1.1").run_id != req.run_id
    assert (old_dir / coordinator_io.WORKER_LAUNCH_FENCE).is_file()
    with pytest.raises(SystemExit, match="already exists"):
        runsetup._claim_run_dir(old_dir)
    assert load_state(engine.run_dir).tasks["1.1"].phase == Phase.DONE


def test_resume_holds_an_unrecorded_launch_that_claimed_its_run(project_v7):
    """A launch whose pid was never saved already claimed its run dir but has
    not composed it: it may still be starting, so the resume never spawns a
    second worker for `1.1`. The record is faulted naming that launch and the
    run pauses at worker-drain; a later resume asks again.
    Ablation (performed): drop the `_fence_unrecorded_launch` call in
    `_readopt_workers` — `1.1` is spawned a second time and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    state, req = _resumed_after_an_unrecorded_launch(project_v7, tree, spawner)
    runs.run_dir_for(project_v7.project, req.run_id).mkdir(parents=True)  # the launch's claim

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(limit=10), state=state
    )

    summary = engine.run()

    assert summary.paused
    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert not _kinds(engine, "worker-redispatched") and not spawner.resumes
    final = load_state(engine.run_dir)
    assert final.paused_stage == PAUSE_WORKER_DRAIN
    record = final.workers["1.1"]
    assert (record["state"], record["run_id"]) == ("faulted", req.run_id)
    assert "may still be starting" in record["detail"]


@pytest.mark.parametrize("publishes", [True, False])
def test_resume_readopts_an_unrecorded_launch_caught_mid_publication(project_v7, publishes):
    """A launch whose pid was never saved has composed its run (``state.json``
    is there) but not yet published ``engine.pid``: its composer holds the
    worker's state lock between the two. The resume waits that publication
    out and re-adopts the live engine the pid file then names
    (`worker-readopted` ``alive``, its pid recorded), never a ``resume`` that
    would only refuse and leave the record following that exited process.
    With no engine published (the composer died before its pid), the run is
    resumed in place as today.
    Ablation (performed): drop the `composed_worker_engine` re-read in
    `_readopt_workers` — the publishing worker is resumed (`worker-redispatched`
    ``resume``) and the ``publishes`` case FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    state, req = _resumed_after_an_unrecorded_launch(project_v7, tree, spawner)
    worker_dir = runs.run_dir_for(project_v7.project, req.run_id)
    worker_dir.mkdir(parents=True)
    save_state(
        worker_dir,
        RunState(
            run_id=req.run_id,
            project=str(project_v7.project),
            started_at="now",
            source="tickets",
            worker_of=state.run_id,
            worker_slot=req.slot,
            worker_slots=req.slots,
            worker_base=req.base,
            tasks={"1.1": StoryTask(story_key="1.1", epic=0)},
        ),
    )
    assert not (worker_dir / runs.PID_FILE).exists()
    # The launched worker: a live process held by this test (its Popen handle
    # keeps the pid from reuse).
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    held = threading.Event()

    def compose() -> None:
        with state_lock(worker_dir):
            held.set()
            time.sleep(0.5)  # long past the resume's first liveness read
            runs.write_named_pid(worker_dir / runs.PID_FILE, worker.pid)

    composer = threading.Thread(target=compose, daemon=True)
    holder: dict[str, TicketsEngine] = {}

    def resumed_tick(n: int) -> None:
        if publishes and n == 1:
            record = load_state(holder["engine"].run_dir).workers["1.1"]
            assert (record["state"], record["pid"]) == ("running", worker.pid)
        if publishes and n == 2:
            worker.kill()  # the published engine exits, its unit built
            worker.wait(timeout=30)
            spawner.complete("1.1")
        if not publishes and "1.1" in spawner.running() and "1.1" not in spawner.commits:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=state
    )
    holder["engine"] = engine
    try:
        if publishes:
            composer.start()
            assert held.wait(30)
        summary = engine.run()
    finally:
        if publishes:
            composer.join(30)
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=30)

    assert not summary.paused and not summary.crashed, summary.crash_error
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    redispatched = [(e["story_key"], e["mode"]) for e in _kinds(engine, "worker-redispatched")]
    if publishes:
        assert readopted == [("1.1", "alive")]
        assert not redispatched and not spawner.resumes
    else:
        assert not readopted
        assert redispatched == [("1.1", "resume")]
        assert [r[1] for r in spawner.resumes] == [req.run_id]
    assert [r.unit for r in spawner.requests] == ["1.1"]
    final = load_state(engine.run_dir)
    assert final.finished and final.tasks["1.1"].phase == Phase.DONE


def test_poll_reads_dead_a_worker_whose_pid_file_names_its_recorded_pid(project_v7, monkeypatch):
    """The recorded-pid fallback never masks an exit: `1.1`'s run reads dead and
    its own pid file names the recorded pid, so the poll reads it dead even
    while that pid probes alive (a reused pid) — it ends without an outcome and
    the run pauses at worker-drain naming it.
    Ablation (performed): drop the `read_pid_identity(run_dir)[0] == pid` check
    in `coordinator_io.worker_liveness` — the worker reads unknown forever and
    this FAILS on the tick clock's deadlock guard."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    monkeypatch.setattr("bmad_loop.coordinator_io._recorded_pid_alive", lambda pid, identity: True)

    def on_tick(n: int) -> None:
        if n == 2:
            req = spawner.request("1.1")
            worker_dir = runs.run_dir_for(project_v7.project, req.run_id)
            worker_dir.mkdir(parents=True, exist_ok=True)
            pid = load_state(engine.run_dir).workers["1.1"]["pid"]
            (worker_dir / runs.PID_FILE).write_text(f"{pid} 1.0", encoding="utf-8")
            spawner.die("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(on_tick, limit=10)
    )

    summary = engine.run()

    assert summary.paused
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert state.workers["1.1"]["state"] == "dead"
    assert "exited without an outcome" in state.workers["1.1"]["detail"]


def test_hard_stop_passes_each_worker_its_launch_handle_and_recorded_identity(project_v7):
    """The coordinator's own hard stop hands each worker's stop the launch
    handle it holds and the record's pid and spawn identity, so a worker that
    has not published its pid file is stopped through its own process."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    seen: list[tuple[WorkerHandle | None, int, float | None]] = []
    spawned: list[WorkerHandle] = []

    class Spawner(FakeWorkerSpawner):
        def spawn(self, req: WorkerSpawnRequest) -> WorkerHandle:
            handle = dataclasses.replace(super().spawn(req), identity=123.5)
            spawned.append(handle)
            return handle

        def stop(
            self, run_dir: Path, handle: WorkerHandle | None, *, pid: int, identity: float | None
        ) -> str:
            seen.append((handle, pid, identity))
            return super().stop(run_dir, handle, pid=pid, identity=identity)

    spawner = Spawner()
    first, req = _hard_stopped_with_one_worker(project_v7, tree, spawner)

    [(handle, pid, identity)] = seen
    # The very handle the spawn returned, never one rebuilt from the record (a
    # rebuilt one would lose `proc`, the only way to stop an unpublished worker).
    assert handle is spawned[0]
    assert handle.run_id == req.run_id and handle.identity == 123.5
    assert pid == handle.pid and identity == 123.5
    record = load_state(first.run_dir).workers["1.1"]
    assert (record["pid"], record["pid_identity"], record["state"]) == (pid, 123.5, "stopped")


def test_hard_stop_saves_stopped_records_before_journaling_them(project_v7, monkeypatch):
    """The fan-out saves the ``stopped`` records before it journals them, so a
    journal that cannot be written (a full run dir) loses no stopped record.
    Ablation (performed): move `self._save()` back after the journal loop in
    `_fan_out_hard_stop` — the record stays ``running`` on disk and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    state = RunState(
        run_id="test-run",
        project=str(project_v7.project),
        started_at="now",
        initiative=project_v7.initiative,
        initiative_folder=str(project_v7.initiative_folder),
        target_branch=verify.current_branch(project_v7.project),
    )
    state.workers["1.1"] = WorkerRecord(
        "1.1", "20991231-000000-0001", 1, 4242, 1, "", "running"
    ).to_dict()
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=state
    )
    engine._save()

    def failing_append(kind: str, **fields: Any) -> None:
        raise OSError(f"cannot journal {kind}")

    monkeypatch.setattr(engine.journal, "append", failing_append)

    with pytest.raises(OSError, match="worker-stop"):
        engine._fan_out_hard_stop()

    assert load_state(engine.run_dir).workers["1.1"]["state"] == "stopped"


def test_resume_integrates_an_adopted_unit_only_behind_its_head(project_v7):
    """A coordinator paused with `1.1`'s worker escalated at the lane head and
    `1.2` adopted BUILT behind it. Resumed while `1.1` is still escalated, the
    run pauses again on it — and `1.2` must not land ahead of it: the resume's
    replay pass leaves a queued unit to the lane.
    Ablation (performed): make `TicketsEngine._replay_defers_to_lane` return
    False — the replay pass integrates `1.2` ahead of `1.1` and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.pause("1.1", "CRITICAL: the spec contradicts itself")
        if n == 4:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    assert first.run().paused
    paused = load_state(first.run_dir)
    assert paused.tasks["1.2"].phase == Phase.BUILT
    assert paused.integration_queue == ["1.1", "1.2"]

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )

    summary = engine.run()

    assert summary.paused
    assert not _on_target(project_v7, engine, spawner.commits["1.2"])
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert spawner.resumes == []
    assert _kinds(engine, "resume-integrate") == []


def test_coordinator_journals_an_adoption_whose_worker_journal_was_unread(project_v7, monkeypatch):
    """When adoption reports a degrade (`adopt_worker_unit`'s ``on_degrade``: the
    worker's journal could not be read for the handoff dedupe), the coordinator
    journals ``worker-handoff-dedupe-unread`` naming the unit, its worker run
    and the reason — and the unit still lands.

    Ablation (performed): drop the engine's ``on_degrade`` argument — the
    wrapper finds no callback and the one-row unpack FAILS."""
    real = coordinator_flow_mod.adopt_worker_unit

    def adopt(**kw: Any) -> StoryTask:
        task = real(**kw)
        if kw["story_key"] == "1.2" and kw.get("on_degrade") is not None:
            kw["on_degrade"]("simulated unread journal")
        return task

    monkeypatch.setattr(coordinator_flow_mod, "adopt_worker_unit", adopt)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    [row] = _kinds(engine, "worker-handoff-dedupe-unread")
    assert row["story_key"] == "1.2"
    assert row["run_id"] == spawner.request("1.2").run_id
    assert row["reason"] == "simulated unread journal"
    assert load_state(engine.run_dir).tasks["1.2"].phase == Phase.DONE


# ------------------------------------------------- faulted worker records


def _fault_adoption_of(monkeypatch, key: str) -> dict[str, bool]:
    """Make `adopt_worker_unit` refuse ``key`` while the returned flag is on."""
    real = coordinator_flow_mod.adopt_worker_unit
    on = {"on": True}

    def adopt(**kw: Any) -> StoryTask:
        if on["on"] and kw["story_key"] == key:
            raise WorkerAdoptionError("its worktree could not be adopted (simulated)")
        return real(**kw)

    monkeypatch.setattr(coordinator_flow_mod, "adopt_worker_unit", adopt)
    return on


def _write_garbage_outcome(spawner: FakeWorkerSpawner, key: str, kind: str = "torn") -> None:
    """Leave ``key``'s worker run an untrustworthy ``worker-outcome.json``:
    ``torn`` JSON, or a ``directory`` at its path (a read that raises OSError)."""
    req = spawner.request(key)
    worker_dir = runs.run_dir_for(req.project, req.run_id)
    worker_dir.mkdir(parents=True, exist_ok=True)
    path = worker_dir / workerrun.WORKER_OUTCOME_FILE
    if kind == "directory":
        path.mkdir()
    else:
        path.write_text("{torn", encoding="utf-8")


_UNREADABLE_OUTCOMES = pytest.mark.parametrize("outcome", ["torn", "directory"])


def test_refused_adoption_drains_siblings_then_pauses_and_resume_retries(project_v7, monkeypatch):
    """`1.1`'s worker exits BUILT but its adoption is refused while `1.2` still
    runs. The record turns `faulted` (`worker-faulted`) and starts a pause drain
    instead of pausing on the spot: nothing more is admitted, `1.2` is still
    polled and adopted, and only then does the run pause once at `worker-drain`
    naming `1.1`'s fault and the parent resume that retries it. That resume
    re-adopts `1.1` and both units land in dispatch order.
    Ablation (performed): raise `RunPaused` at once on `WorkerAdoptionError` in
    `_poll_workers` — the run pauses before `1.2` is adopted and this FAILS."""
    tree = _tree(
        project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2"), ticket_row("1.3"))
    )
    spawner = FakeWorkerSpawner()
    refusing = _fault_adoption_of(monkeypatch, "1.1")

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if n == 6:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    assert first.run().paused
    assert [r.unit for r in spawner.requests] == ["1.1", "1.2"]
    a_run = spawner.request("1.1").run_id
    state = load_state(first.run_dir)
    assert state.workers["1.2"]["state"] == "built"
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    reason = state.paused_reason or ""
    assert f"{a_run} for 1.1 faulted: its unit cannot be adopted" in reason
    assert "bmad-loop resume test-run retries it" in reason
    assert "built and waiting behind them: 1.2" in reason
    assert "resolve" not in reason
    assert state.workers["1.1"]["state"] == "faulted"
    assert state.workers["1.2"]["state"] == "built"
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert not _on_target(project_v7, first, spawner.commits["1.2"])
    [faulted] = _kinds(first, "worker-faulted")
    assert (faulted["story_key"], faulted["run_id"]) == ("1.1", a_run)
    assert "simulated" in faulted["error"]
    assert len(_kinds(first, "run-paused")) == 1

    refusing["on"] = False

    def resumed_tick(n: int) -> None:
        del n
        for key in spawner.running():
            if key not in spawner.commits:
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.resumes == []
    final = load_state(engine.run_dir)
    assert final.tasks["1.1"].phase == final.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner)[:2] == ["1.1", "1.2"]


@_UNREADABLE_OUTCOMES
def test_unreadable_outcome_drains_siblings_then_pauses(project_v7, outcome):
    """`1.1`'s worker exits leaving a torn `worker-outcome.json` (or a directory
    at its path, whose read raises OSError) while `1.2` runs: `1.1` turns
    `faulted` and drains; `1.2` is adopted; the run pauses once at
    `worker-drain` naming the unreadable outcome.
    Ablation (performed): raise `RunPaused` at once on `WorkerOutcomeError` in
    `_poll_workers` — the run pauses before `1.2` is adopted and this FAILS;
    drop the OSError arm of `workerrun.read_worker_outcome` — the ``directory``
    row crashes the run with IsADirectoryError and FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.die("1.1")
            _write_garbage_outcome(spawner, "1.1", outcome)
        if n == 6:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    assert engine.run().paused
    state = load_state(engine.run_dir)
    assert state.workers["1.2"]["state"] == "built"
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    reason = state.paused_reason or ""
    assert "faulted: unreadable worker-outcome.json" in reason
    assert "built and waiting behind them: 1.2" in reason
    assert state.workers["1.1"]["state"] == "faulted"
    assert state.workers["1.2"]["state"] == "built"
    assert [e["story_key"] for e in _kinds(engine, "worker-faulted")] == ["1.1"]
    assert len(_kinds(engine, "run-paused")) == 1


@_UNREADABLE_OUTCOMES
def test_resume_faults_an_unreadable_worker_and_still_readopts_the_rest(project_v7, outcome):
    """A hard-stopped coordinator is resumed with `1.1`'s worker dead behind a
    torn `worker-outcome.json` (or a directory at its path, whose read raises
    OSError) and `1.2`'s still alive. The re-adoption marks `1.1` `faulted` and
    goes on to re-adopt `1.2`, which is then adopted when it finishes; the run
    pauses at `worker-drain` naming `1.1`.
    Ablation (performed): raise `RunPaused` at once on `WorkerOutcomeError` in
    `_readopt_workers` — `1.2` is never re-adopted and this FAILS; drop the
    OSError arm of `workerrun.read_worker_outcome` — the ``directory`` row
    crashes the resume with IsADirectoryError and FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    holder["engine"] = first
    first.run()
    before = load_state(first.run_dir)
    old = {r.unit: r for r in spawner.requests}
    w1 = runs.run_dir_for(project_v7.project, old["1.1"].run_id)
    w1.mkdir(parents=True, exist_ok=True)
    save_state(
        w1,
        RunState(
            run_id=old["1.1"].run_id,
            project=str(project_v7.project),
            started_at="now",
            source="tickets",
            worker_of=before.run_id,
            worker_slot=old["1.1"].slot,
            worker_slots=2,
            worker_base=old["1.1"].base,
            tasks={"1.1": StoryTask(story_key="1.1", epic=0)},
        ),
    )
    _write_garbage_outcome(spawner, "1.1", outcome)
    spawner.forced[old["1.2"].run_id] = "alive"

    def resumed_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )

    summary = engine.run()

    assert summary.paused
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    assert readopted == [("1.2", "alive")]
    assert spawner.resumes == []
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    assert "faulted: unreadable worker-outcome.json" in (state.paused_reason or "")
    assert state.workers["1.1"]["state"] == "faulted"
    assert state.workers["1.2"]["state"] == "built"


def test_resume_republishes_a_finished_workers_missing_outcome(project_v7):
    """`1.1`'s worker saves its finished BUILT state but never publishes
    `worker-outcome.json` (it died between the two, or the write faulted). The
    first run reads it dead without an outcome and pauses. The resume — whose
    `bmad-loop resume <worker>` a finished run would refuse, modeled by a
    relaunch that exits at once — republishes the outcome from the worker's
    validated state (`worker-outcome-republished`), never relaunches it, and
    adopts and lands `1.1` ahead of `1.2`.
    Ablation (performed): drop the republish arm in `_readopt_workers` — the
    worker is relaunched, still has no outcome, the resume pauses again and this
    FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
            req = spawner.request("1.1")
            (runs.run_dir_for(req.project, req.run_id) / workerrun.WORKER_OUTCOME_FILE).unlink()
        if n == 5:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    assert first.run().paused
    assert load_state(first.run_dir).workers["1.1"]["state"] == "dead"

    real_resume = spawner.resume

    def finished_refuses(project: Path, run_id: str, log_path: Path, *, slot: int, slots: int):
        handle = real_resume(project, run_id, log_path, slot=slot, slots=slots)
        spawner.forced[run_id] = "dead"
        return handle

    spawner.resume = finished_refuses  # type: ignore[method-assign]
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.resumes == []
    [republished] = _kinds(engine, "worker-outcome-republished")
    assert republished["story_key"] == "1.1" and republished["phase"] == "built"
    assert republished["run_id"] == spawner.request("1.1").run_id
    final = load_state(engine.run_dir)
    assert final.tasks["1.1"].phase == final.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner)[:2] == ["1.1", "1.2"]


@_UNREADABLE_OUTCOMES
def test_removing_an_unreadable_outcome_lets_the_resume_republish_it(project_v7, outcome):
    """`1.1`'s worker finishes BUILT but leaves a torn `worker-outcome.json` (or a
    directory at its path). The run pauses with `1.1` `faulted`, its reason naming
    the repair. A plain resume re-reads the same file and faults it again, never
    relaunching the worker; once the operator removes that path, the next resume
    republishes the outcome from the worker's finished state and lands `1.1`
    ahead of `1.2`.
    Ablation (performed): drop the remedy from `_unreadable_outcome_detail` — the
    reason no longer names it and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def outcome_path() -> Path:
        req = spawner.request("1.1")
        return runs.run_dir_for(req.project, req.run_id) / workerrun.WORKER_OUTCOME_FILE

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
            outcome_path().unlink()
            _write_garbage_outcome(spawner, "1.1", outcome)
        if n == 5:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    assert first.run().paused
    state = load_state(first.run_dir)
    assert state.workers["1.1"]["state"] == "faulted"
    assert "delete that file and the parent's resume republishes it" in (state.paused_reason or "")

    real_resume = spawner.resume

    def finished_refuses(project: Path, run_id: str, log_path: Path, *, slot: int, slots: int):
        handle = real_resume(project, run_id, log_path, slot=slot, slots=slots)
        spawner.forced[run_id] = "dead"
        return handle

    spawner.resume = finished_refuses  # type: ignore[method-assign]
    again, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )

    assert again.run().paused  # the same file, the same fault
    assert load_state(again.run_dir).workers["1.1"]["state"] == "faulted"
    assert spawner.resumes == []

    path = outcome_path()
    path.rmdir() if path.is_dir() else path.unlink()
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(again)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.resumes == []
    [republished] = _kinds(engine, "worker-outcome-republished")
    assert republished["story_key"] == "1.1" and republished["phase"] == "built"
    final = load_state(engine.run_dir)
    assert final.tasks["1.1"].phase == final.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner)[:2] == ["1.1", "1.2"]


def test_a_deferred_unit_its_worker_tore_down_retires_without_pausing(project_v7):
    """Under ``keep_failed = false`` a worker removes its DEFERRED unit's tree
    itself. The coordinator adopts it unmounted and the lane retires it; `1.2`
    lands behind it and the run never pauses at `worker-drain`.
    Ablation (performed): drop `adopt_worker_unit`'s torn-down arm — the
    adoption is refused, the run pauses and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1", Phase.DEFERRED)
            req = spawner.request("1.1")
            tree_dir = unit_worktrees_dir(runs.run_dir_for(req.project, req.run_id))
            verify.worktree_remove(req.project, tree_dir / safe_segment("1.1"), force=True)
        if n == 5:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == Phase.DEFERRED
    assert state.tasks["1.1"].worktree_path == ""
    assert state.workers["1.1"]["state"] == "integrated"
    assert state.tasks["1.2"].phase == Phase.DONE
    assert _on_target(project_v7, engine, spawner.commits["1.2"])
    assert _kinds(engine, "worker-faulted") == []


# ------------------------------------------- workers paused at an approval


def _plan_pause(spawner: FakeWorkerSpawner, key: str, stage: str = PAUSE_PLAN_CHECKPOINT) -> str:
    """Pause ``key``'s worker at ``stage``; returns the spec path it names."""
    spawner.pause(key, f"plan checkpoint for {key}: review the spec, then resume", stage=stage)
    req = spawner.request(key)
    return str(runs.run_dir_for(req.project, req.run_id) / f"spec-{key}.md")


@pytest.mark.parametrize("stage", [PAUSE_PLAN_CHECKPOINT, PAUSE_SPEC_APPROVAL])
def test_a_worker_paused_for_approval_is_never_resumed_by_the_parent(project_v7, stage):
    """`1.1`'s worker pauses at an approval stage while `1.2` runs. The drain
    settles into a `worker-drain` pause naming `1.1`'s spec and its own
    `bmad-loop resume <worker>`, never `resolve` (it refuses the stage). The
    parent's resume does NOT resume that worker — resuming it is the approval —
    so the run pauses on it again. Once the operator resumed the worker and it
    built its unit, the next parent resume adopts it and both units land in
    dispatch order.
    Ablation (performed): delete the `APPROVAL_STAGES` arm of `_readopt_workers`
    — the parent resume re-dispatches `1.1` (`spawner.resumes`) and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    spec: list[str] = []

    def on_tick(n: int) -> None:
        if n == 3:
            spec.append(_plan_pause(spawner, "1.1", stage))
        if n == 6:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    assert first.run().paused
    a_run = spawner.request("1.1").run_id
    state = load_state(first.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    reason = state.paused_reason or ""
    assert f"(spec {spec[0]}) — review its plan, then bmad-loop resume {a_run}" in reason
    assert "resolve" not in reason
    assert "built and waiting behind them: 1.2" in reason
    assert state.workers["1.1"]["state"] == "paused"
    assert state.workers["1.1"]["pause_stage"] == stage

    again, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )

    assert again.run().paused
    assert spawner.resumes == []
    state = load_state(again.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    assert f"bmad-loop resume {a_run} to approve it" in (state.paused_reason or "")
    assert state.workers["1.1"]["state"] == "paused"
    assert state.tasks["1.2"].phase == Phase.BUILT
    assert not _on_target(project_v7, again, spawner.commits["1.2"])

    # the operator reviewed the plan and ran `bmad-loop resume <worker>`: it built
    spawner.complete("1.1")
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(again)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.resumes == []
    final = load_state(engine.run_dir)
    assert final.tasks["1.1"].phase == final.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


def test_resume_adopts_an_approved_worker_that_died_before_rewriting_its_outcome(
    project_v7,
):
    """`1.1`'s worker pauses at a plan checkpoint and the run pauses on it. A
    parent resume before the approval keeps it paused and republishes nothing.
    Then the operator's `bmad-loop resume <worker>` approves it: it saves its
    finished BUILT state but dies before rewriting `worker-outcome.json`, so the
    stale plan-checkpoint outcome stays. The next parent resume replaces it from
    the finished state (`worker-outcome-republished`), never relaunches the
    worker (a finished run refuses `resume`, modeled by a relaunch that exits at
    once), and lands `1.1` ahead of `1.2`.
    Ablation (performed): restrict the republish arm of `_readopt_workers` to an
    absent outcome again — the worker is relaunched, its stale pause is read
    again, the resume pauses and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            _plan_pause(spawner, "1.1")
        if n == 6:
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    assert first.run().paused
    req = spawner.request("1.1")
    outcome_file = runs.run_dir_for(req.project, req.run_id) / workerrun.WORKER_OUTCOME_FILE
    stale = outcome_file.read_bytes()

    again, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )
    assert again.run().paused
    assert spawner.resumes == []
    assert _kinds(again, "worker-outcome-republished") == []
    assert outcome_file.read_bytes() == stale
    assert load_state(again.run_dir).workers["1.1"]["state"] == "paused"

    # approved by the operator: built and finished, but the old outcome stands
    spawner.complete("1.1")
    outcome_file.write_bytes(stale)
    real_resume = spawner.resume

    def finished_refuses(project: Path, run_id: str, log_path: Path, *, slot: int, slots: int):
        handle = real_resume(project, run_id, log_path, slot=slot, slots=slots)
        spawner.forced[run_id] = "dead"
        return handle

    spawner.resume = finished_refuses  # type: ignore[method-assign]
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(again)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.resumes == []
    [republished] = _kinds(engine, "worker-outcome-republished")
    assert republished["story_key"] == "1.1" and republished["phase"] == "built"
    final = load_state(engine.run_dir)
    assert final.tasks["1.1"].phase == final.tasks["1.2"].phase == Phase.DONE
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


def test_a_hard_stop_never_lets_the_parent_resume_approve_a_plan(project_v7):
    """`1.1`'s worker pauses at a plan checkpoint, then a hard stop lands while
    `1.2` still runs: the run stops with `1.1`'s record `paused` and its drain
    never settled, so no pause ever named the plan. The resume reads the worker
    run's own pause stage and keeps it paused (no `spawner.resume` for it); `1.2`
    is re-dispatched and adopted, and the run pauses on `1.1` naming its own
    `bmad-loop resume <worker>`.
    Ablation (performed): delete the `APPROVAL_STAGES` arm of `_readopt_workers`
    — the resume re-dispatches `1.1`, silently approving its plan, and this
    FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 3:
            _plan_pause(spawner, "1.1")
        if n == 5:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    holder["engine"] = first
    first.run()
    before = load_state(first.run_dir)
    assert before.stopped and not before.paused_stage
    assert before.workers["1.1"]["state"] == "paused"
    assert before.workers["1.2"]["state"] == "stopped"
    a_run = spawner.request("1.1").run_id

    def resumed_tick(n: int) -> None:
        del n
        for key in spawner.running():
            if key == "1.2" and key not in spawner.commits:
                spawner.complete(key)

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )

    summary = engine.run()

    assert summary.paused
    assert a_run not in [r[1] for r in spawner.resumes]
    assert [r.unit for r in spawner.requests].count("1.1") == 1
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN and state.paused_story_key == "1.1"
    assert f"bmad-loop resume {a_run} to approve it" in (state.paused_reason or "")
    assert state.workers["1.1"]["state"] == "paused"
    assert state.workers["1.1"]["pause_stage"] == PAUSE_PLAN_CHECKPOINT
    assert state.workers["1.2"]["state"] == "built"
    assert (
        load_state(runs.run_dir_for(project_v7.project, a_run)).tasks["1.1"].plan_checkpoint_pending
    )


# ------------------------------------- resume under a lowered max_parallel


def test_resume_at_max_parallel_one_lands_leftover_workers_in_dispatch_order(project_v7):
    """A parallel run is hard-stopped with `1.2`'s worker still running and `1.3`
    adopted BUILT behind it in the lane. The operator lowers max_parallel to 1
    and resumes. The run keeps coordinating its leftover units: `1.2`'s live
    worker is re-adopted (never re-spawned), both units land in dispatch order,
    nothing new is admitted to a worker, and only then does the sequential pick
    loop take over and build `1.1` in-process, on top of both.
    Ablation (performed): make `_settling` return False — the resume no longer
    coordinates and pauses on the stranded-units backstop instead — this FAILS;
    drop that backstop too and the sequential loop builds `1.1` behind `1.2`'s
    never-adopted placeholder and pauses with `1.1` built but not integrated —
    this FAILS."""
    first_tree = _tree(project_v7, ready_to_start=(ticket_row("1.2"), ticket_row("1.3")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        del n
        engine = holder["engine"]
        if "1.3" in spawner.running():
            spawner.complete("1.3")
        elif (task := engine.state.tasks.get("1.3")) is not None and task.phase is Phase.BUILT:
            _lodge(engine, "hard")

    first, _, _ = make_coordinator(
        project_v7, first_tree, spawner=spawner, clock=TickClock(first_tick)
    )
    holder["engine"] = first
    first.run()
    assert load_state(first.run_dir).stopped
    stopped = load_state(first.run_dir)
    assert stopped.workers["1.2"]["state"] == "stopped"
    assert stopped.tasks["1.3"].phase == Phase.BUILT
    assert stopped.integration_queue == ["1.2", "1.3"]
    old = {r.unit: r for r in spawner.requests}
    spawner.forced[old["1.2"].run_id] = "alive"  # the hard stop did not reach it

    # the resumed tree also offers 1.1, which the sequential loop builds in-process
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1"),),
        others=(ticket_row("1.2"), ticket_row("1.3")),
    )
    plan = Path(tree.finds["1.1"].plan)

    def resumed_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.2")

    engine, adapter, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(resumed_tick),
        max_parallel=1,
        state=_resumed(first),
        script=[_builds(project_v7, tree, plan)],
    )
    assert engine._coordinating is True

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    assert readopted == [("1.2", "alive")]
    assert [r.unit for r in spawner.requests] == ["1.2", "1.3"]
    assert spawner.resumes == []
    assert _kinds(engine, "resume-integrate") == []
    [settling] = _kinds(engine, "coordinator-settling")
    assert settling["count"] == 2
    assert _landed_order(project_v7, engine, spawner) == ["1.2", "1.3"]
    final = load_state(engine.run_dir)
    assert final.finished and final.integration_queue == []
    assert {k: final.workers[k]["state"] for k in ("1.2", "1.3")} == {
        "1.2": "integrated",
        "1.3": "integrated",
    }
    assert {final.tasks[k].phase for k in ("1.1", "1.2", "1.3")} == {Phase.DONE}
    # 1.1 was built in-process, after both leftover units landed
    assert len(adapter.sessions) == 1
    assert verify.is_ancestor(
        project_v7.project, spawner.commits["1.3"], final.tasks["1.1"].commit_sha
    )
    assert _on_target(project_v7, engine, final.tasks["1.1"].commit_sha)


def test_resume_at_max_parallel_one_with_nothing_left_is_the_sequential_loop(project_v7):
    """A parallel run stopped gracefully after its only worker's unit landed: every
    worker record is integrated and the lane is empty. Resumed with max_parallel
    lowered to 1, it is the plain sequential loop — no coordinator tick, no
    worker spawned, `1.1` built in-process — and the stale stop drain is
    cleared, not carried into status.
    Ablation (performed): make `_settling` read any worker record as
    unsettled — `_coordinating` turns True and this FAILS."""
    first_tree = _tree(project_v7, ready_to_start=(ticket_row("1.2"),))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 1:
            spawner.complete("1.2")
            _lodge(holder["engine"], "graceful")

    first, _, _ = make_coordinator(
        project_v7, first_tree, spawner=spawner, clock=TickClock(first_tick)
    )
    holder["engine"] = first
    first.run()
    assert load_state(first.run_dir).stopped
    stopped = load_state(first.run_dir)
    assert stopped.workers["1.2"]["state"] == "integrated"
    assert stopped.integration_queue == []
    assert stopped.draining is not None and stopped.draining["reason"] == "stop"

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),), others=(ticket_row("1.2"),))
    plan = Path(tree.finds["1.1"].plan)
    clock = TickClock()
    engine, adapter, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=clock,
        max_parallel=1,
        state=_resumed(first),
        script=[_builds(project_v7, tree, plan)],
    )
    assert engine._coordinating is False

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert clock.ticks == 0
    assert [r.unit for r in spawner.requests] == ["1.2"]
    assert _kinds(engine, "coordinator-settling") == []
    assert [e["reason"] for e in _kinds(engine, "drain-cleared")] == ["stop"]
    assert len(adapter.sessions) == 1
    final = load_state(engine.run_dir)
    assert final.finished and final.draining is None
    assert final.tasks["1.1"].phase == Phase.DONE


def test_resume_at_max_parallel_one_tells_a_resumed_worker_its_own_slot_count(project_v7):
    """Hard-stopped with both workers stopped and composed, the run resumes with
    max_parallel lowered to 1. Each worker run is resumed in its own slot, and
    `BMAD_LOOP_SLOTS` still covers the highest slot a worker holds (a worker run
    refuses a slot above its slot count); both units land in dispatch order.
    Ablation (performed): pass `slots=self.policy.scm.max_parallel` from
    `_readopt_workers` — slot 2 is resumed with slots 1 and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    holder["engine"] = first
    first.run()
    assert load_state(first.run_dir).stopped
    before = load_state(first.run_dir)
    assert {r["state"] for r in before.workers.values()} == {"stopped"}
    for req in spawner.requests:
        wdir = runs.run_dir_for(project_v7.project, req.run_id)
        wdir.mkdir(parents=True, exist_ok=True)
        save_state(
            wdir,
            RunState(
                run_id=req.run_id,
                project=str(project_v7.project),
                started_at="now",
                source="tickets",
                worker_of=before.run_id,
                worker_slot=req.slot,
                worker_slots=2,
                worker_base=req.base,
                stopped=True,
                tasks={req.unit: StoryTask(story_key=req.unit, epic=0)},
            ),
        )

    def resumed_tick(n: int) -> None:
        if n == 1:
            spawner.complete("1.2")
        if n == 2:
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7,
        tree,
        spawner=spawner,
        clock=TickClock(resumed_tick),
        max_parallel=1,
        state=_resumed(first),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    old = {r.unit: r for r in spawner.requests}
    assert [(r[1], r[3], r[4]) for r in spawner.resumes] == [
        (old["1.1"].run_id, 1, 2),
        (old["1.2"].run_id, 2, 2),
    ]
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]
    assert load_state(engine.run_dir).finished


def test_resume_refuses_to_run_leftover_workers_sequentially_without_a_coordinator(project_v7):
    """A parallel run stopped with a worker unsettled, resumed under a config
    that cannot coordinate (max_parallel 1 and a fast-forward merge): the run
    pauses at `worker-drain` naming the units and the `[scm]` settings to
    restore, instead of building sequentially past them.
    Ablation (performed): drop the `_refuse_stranded_units` call from `_loop` —
    the run finishes with `1.2` never landed and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.2"),))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 1:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    holder["engine"] = first
    first.run()
    assert load_state(first.run_dir).stopped

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), max_parallel=1, state=_resumed(first)
    )
    engine.policy = dataclasses.replace(
        engine.policy, scm=dataclasses.replace(engine.policy.scm, merge_strategy="ff")
    )
    assert engine._coordinating is False

    summary = engine.run()

    assert summary.paused
    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_WORKER_DRAIN, "1.2")
    assert "parallel units 1.2 are not landed yet" in (state.paused_reason or "")
    assert 'isolation = "worktree"' in (state.paused_reason or "")
    assert not state.finished


def test_a_stop_drain_left_by_an_earlier_process_never_skips_a_done_checkpoint(project_v7):
    """A ``stop`` drain persisted by an earlier coordinator process (a graceful
    stop that settled, or one cut short by a hard stop or a crash) is stale
    until this process' resume clears it (`_resume_coordination`). A unit the
    resume's replay pass or `_finish_inflight` lands before that must not read
    it as a pending graceful stop: its done_checkpoint still pauses. Once this
    process resumed coordination, a stored ``stop`` drain is its own and skips
    the checkpoint (`test_graceful_stop_skips_the_done_checkpoint_of_a_unit_landed_under_it`).
    Ablation (performed): read the stored drain in `_graceful_stop_pending`
    whether or not this process resumed coordination — `1.1`'s checkpoint is
    skipped (`checkpoint-skip-last`, reason `graceful-stop`) and this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(ticket_row("1.1", done_checkpoint=True), ticket_row("1.2")),
    )
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock(lambda _n: None)
    )
    engine.state.draining = Drain("stop", "").to_dict()
    task = StoryTask(
        story_key="1.1",
        epic=1,
        phase=Phase.DONE,
        ticket=TicketBinding(
            ref="1.1",
            id="1",
            epic_slug="epic-1",
            epic_id="1",
            title="t",
            plan="",
            risk="low",
            refined=False,
            plan_checkpoint=False,
            done_checkpoint=True,
            hitl=False,
        ),
    )
    engine.state.tasks["1.1"] = task

    with pytest.raises(RunPaused) as caught:
        engine._after_story(task)

    assert caught.value.stage == PAUSE_STORY_CHECKPOINT
    assert _kinds(engine, "checkpoint-skip-last") == []


# ------------------------------------------- a hard stop through an observation


def _stop_once(engine_of: Callable[[], TicketsEngine]) -> Callable[[], None]:
    """Raise `RunStopped` the way the POSIX signal handler does: latch
    ``_stopping`` first, raise once."""

    def fire() -> None:
        engine = engine_of()
        if not engine._stopping:
            engine._stopping = True
            raise RunStopped()

    return fire


def _assert_hard_stopped(engine: TicketsEngine, since: int = 0) -> None:
    """The run hard-stopped (`run-stop`, no pause, no drain) with no drain or
    worker fault journaled past entry ``since``."""
    state = load_state(engine.run_dir)
    assert state.stopped and not state.paused_stage, (state.paused_stage, state.paused_reason)
    assert state.draining is None
    kinds = [e.get("kind") for e in engine.journal.entries()[since:]]
    assert "run-stop" in kinds
    assert "drain-started" not in kinds and "worker-faulted" not in kinds, kinds


@pytest.mark.parametrize("cause", ["store", "stamp"])
def test_coordinator_holds_admission_on_grant_drift(project_v7, cause):
    """The plugin grant store moves after the first dispatch (``store``), or the
    run's grant stamp goes missing (``stamp``): a worker launched now would
    refuse, so no second worker is admitted (`admission-held`, `policy-drift`),
    the running one is still integrated, and the run pauses at `worker-drain`
    naming the grant drift.

    Ablation (performed): drop the grant-stamp comparison from `_config_drifted`
    -> `1.2` is dispatched and both rows FAILED."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    grants = Digest("")

    def drift(req: WorkerSpawnRequest) -> None:
        del req
        if cause == "store":
            grants.value = "granted-since"
        else:
            runs.grants_digest_path_for(project_v7.project, "test-run").unlink()

    spawner = FakeWorkerSpawner(on_spawn=drift)

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        for key in spawner.running():  # under the ablation: let it finish
            if key != "1.1":
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    runs.write_trusted_grants_digest(project_v7.project, "test-run", "")
    engine._grants_probe = grants

    summary = engine.run()

    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert _holds(engine, HOLD_POLICY_DRIFT) == [None]
    assert summary.paused
    state = load_state(engine.run_dir)
    assert state.paused_stage == PAUSE_WORKER_DRAIN
    assert "grant digest mismatch" in (state.paused_reason or "")
    assert state.tasks["1.1"].phase == Phase.DONE
    assert "1.2" not in state.tasks


def test_a_stop_signal_during_the_digest_probe_stops_the_run(project_v7):
    """A stop signal lands while the coordinator probes the config digest with
    `1.1`'s worker running: the run hard-stops and reaches the worker, never
    reading the stop as config drift (a ``policy-drift`` drain that would wait
    on the worker and then pause).
    Ablation (performed): drop the `except RunStopped: raise` arm of
    `_config_drifted` — the run pauses at worker-drain on policy drift and
    this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}
    fire = _stop_once(lambda: holder["engine"])
    calls = [0]

    def probe() -> str:
        calls[0] += 1
        if calls[0] == 2:  # the second tick: 1.1's worker runs
            fire()
        return ""

    def on_tick(n: int) -> None:
        if n == 4:  # under the ablation: let the drain settle
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    engine._digest_probe = probe
    holder["engine"] = engine

    engine.run()

    assert [r.unit for r in spawner.requests] == ["1.1"]
    assert not _holds(engine, HOLD_POLICY_DRIFT)
    _assert_hard_stopped(engine)
    assert spawner.stops == [runs.run_dir_for(project_v7.project, spawner.request("1.1").run_id)]


def test_a_stop_signal_while_reading_a_worker_state_on_resume_stops_the_run(
    project_v7, monkeypatch
):
    """A resumed coordinator reads a dead worker's own run state (it paused at a
    story checkpoint) and a stop signal lands mid-read: the run hard-stops,
    never recording the worker ``faulted`` or draining on it.
    Ablation (performed): drop the `except RunStopped: raise` arm in
    `_readopt_workers` — the worker is faulted, the run pauses and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()

    def first_tick(n: int) -> None:
        if n == 2:
            spawner.pause("1.1", "story checkpoint", stage=PAUSE_STORY_CHECKPOINT)

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    assert first.run().paused
    assert load_state(first.run_dir).workers["1.1"]["state"] == "paused"

    holder: dict[str, TicketsEngine] = {}
    fire = _stop_once(lambda: holder["engine"])
    worker_dir = runs.run_dir_for(project_v7.project, spawner.request("1.1").run_id)
    real = coordinator_flow_mod.load_state

    def reading(run_dir: Path) -> RunState:
        if run_dir == worker_dir:
            fire()
        return real(run_dir)

    monkeypatch.setattr(coordinator_flow_mod, "load_state", reading)
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=_resumed(first)
    )
    holder["engine"] = engine
    since = len(engine.journal.entries())

    engine.run()

    _assert_hard_stopped(engine, since)
    assert not spawner.resumes
    assert load_state(engine.run_dir).workers["1.1"]["state"] != "faulted"


def test_a_stop_signal_while_adopting_a_worker_unit_stops_every_worker(project_v7, monkeypatch):
    """`1.1`'s worker exits BUILT while `1.2`'s still runs, and a stop signal
    lands while `adopt_worker_unit` reads `1.1`'s worker run state: the run
    hard-stops and the fan-out reaches `1.2`, never folding the stop into a
    refused adoption (`worker-faulted`) that would drain on the running
    sibling with every later signal ignored.
    Ablation (performed): drop the `except RunStopped: raise` arm around
    `load_state` in `adopt_worker_unit` — `1.1` is faulted, the run drains and
    pauses, `1.2` is never stopped and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}
    fire = _stop_once(lambda: holder["engine"])
    real = coordinator_io.load_state

    def reading(run_dir: Path, **kw: Any) -> RunState:
        if run_dir == runs.run_dir_for(project_v7.project, spawner.request("1.1").run_id):
            fire()
        return real(run_dir, **kw)

    monkeypatch.setattr(coordinator_io, "load_state", reading)

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete("1.1")
        if n == 6:  # under the ablation: let the drain settle
            for key in spawner.running():
                spawner.complete(key)

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    engine.run()

    _assert_hard_stopped(engine)
    assert runs.run_dir_for(project_v7.project, spawner.request("1.2").run_id) in spawner.stops
    assert load_state(engine.run_dir).workers["1.2"]["state"] == "stopped"


def test_a_stop_signal_while_republishing_a_worker_outcome_stops_every_worker(
    project_v7, monkeypatch
):
    """A resumed coordinator re-adopts `1.1`'s live worker, then republishes the
    outcome of `1.2`'s finished worker that never published one, and a stop
    signal lands mid-republish: the run hard-stops and the fan-out reaches the
    re-adopted `1.1`, never folding the stop into a fault of `1.2` that would
    drain on `1.1` with every later signal ignored.
    Ablation (performed): drop the `except RunStopped: raise` arm around
    `republish_worker_outcome` in `_readopt_workers` — `1.2` is faulted, the
    run drains and pauses, `1.1` is never stopped and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge(holder["engine"], "hard")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(first_tick))
    holder["engine"] = first
    first.run()
    spawner.complete("1.2")
    b_req = spawner.request("1.2")
    (runs.run_dir_for(b_req.project, b_req.run_id) / workerrun.WORKER_OUTCOME_FILE).unlink()
    a_dir = runs.run_dir_for(project_v7.project, spawner.request("1.1").run_id)
    spawner.forced[a_dir.name] = "alive"
    stops_before = len(spawner.stops)

    fire = _stop_once(lambda: holder["engine"])

    def republishing(*_a: Any, **_kw: Any) -> str | None:
        fire()
        return None

    monkeypatch.setattr(coordinator_flow_mod, "republish_worker_outcome", republishing)

    def resumed_tick(n: int) -> None:
        if n == 2:  # under the ablation: let the drain settle
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )
    holder["engine"] = engine
    since = len(engine.journal.entries())

    engine.run()

    _assert_hard_stopped(engine, since)
    assert [e["story_key"] for e in _kinds(engine, "worker-readopted")] == ["1.1"]
    assert a_dir in spawner.stops[stops_before:]
    state = load_state(engine.run_dir)
    assert state.workers["1.1"]["state"] == "stopped"
    assert state.workers["1.2"]["state"] != "faulted"


def test_a_stop_signal_while_reading_a_paused_worker_spec_hint_stops_the_run(
    project_v7, monkeypatch
):
    """`1.1`'s worker pauses at a plan checkpoint and a stop signal lands while
    the poll reads its spec path from the worker run's state: the run
    hard-stops, never folding the stop into the hint (`its spec path cannot be
    read`) and draining into a pause.
    Ablation (performed): drop the `except RunStopped: raise` arm of
    `_worker_spec_hint` — the run pauses at worker-drain and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    holder: dict[str, TicketsEngine] = {}
    fire = _stop_once(lambda: holder["engine"])
    real = coordinator_flow_mod.load_state

    def reading(run_dir: Path) -> RunState:
        if run_dir != holder["engine"].run_dir:
            fire()
        return real(run_dir)

    monkeypatch.setattr(coordinator_flow_mod, "load_state", reading)

    def on_tick(n: int) -> None:
        if n == 2:
            _plan_pause(spawner, "1.1")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    holder["engine"] = engine

    engine.run()

    _assert_hard_stopped(engine)
    assert "spec path cannot be read" not in str(load_state(engine.run_dir).workers["1.1"])


def test_resume_never_gates_a_worker_owned_placeholder_on_its_binding(project_v7):
    """A coordinator hard-stopped with `1.1`'s worker still alive is resumed
    while `tickets.py find` faults. The stale-binding gate asks only of units
    the parent drives itself: `1.1`'s placeholder is its worker's, so the resume
    re-adopts the worker (`worker-readopted`) instead of pausing at
    `ticket-tree` before it, and the unit lands once the worker builds it.
    Ablation (performed): gate every unsettled task in
    `TicketsEngine._finish_inflight` again — the resume pauses at `ticket-tree`
    on the find fault and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()
    first, req = _hard_stopped_with_one_worker(project_v7, tree, spawner)
    assert load_state(first.run_dir).workers["1.1"]["state"] == "stopped"
    spawner.forced[req.run_id] = "alive"
    tree.faults["find"] = TicketsCrashed("tickets.py died")

    def resumed_tick(n: int) -> None:
        if n == 1:
            del tree.faults["find"]
            spawner.complete("1.1")

    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(resumed_tick), state=_resumed(first)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, (summary.crash_error, summary)
    readopted = [(e["story_key"], e["liveness"]) for e in _kinds(engine, "worker-readopted")]
    assert readopted == [("1.1", "alive")]
    final = load_state(engine.run_dir)
    assert final.finished and final.tasks["1.1"].phase == Phase.DONE


# ---------------------------------------- a landing cut short after its teardown


def test_resume_finishes_a_landing_whose_worktree_was_already_torn_down(project_v7, monkeypatch):
    """The lane merges `1.1` and tears its worktree down, then the host is lost
    before its landing phase is saved: `1.1` is still BUILT at the lane head
    with its `unit-merged` row journaled, its code on the target and its
    worktree gone, `1.2` BUILT behind it. The resume's replay pass validates the
    recorded landing against the target and finishes `1.1` without reopening the
    removed worktree; `1.2` still lands through the lane, behind it. `1.1`'s
    done_checkpoint pauses exactly once, from the lane's retirement.
    Ablation (performed): make `TicketsEngine._replay_defers_to_lane` defer every
    queued unit again — the lane reopens `1.1`'s removed worktree and escalates,
    and this FAILS; make `TicketsEngine._lane_runs_after_story` return False —
    the checkpoint pauses twice (replay pass, then lane) and this FAILS."""
    tree = _tree(
        project_v7,
        ready_to_start=(
            ticket_row("1.1", done_checkpoint=True),
            ticket_row("1.2"),
            ticket_row("1.3"),
        ),
    )
    spawner = FakeWorkerSpawner()
    real = WorktreeFlow.finish_publication
    lost: list[str] = []

    def host_lost(self: WorktreeFlow, task: StoryTask, unit: Any) -> None:
        real(self, task, unit)
        if task.story_key == "1.1" and not lost:
            lost.append(task.story_key)
            raise RuntimeError("host lost after the teardown")

    monkeypatch.setattr(WorktreeFlow, "finish_publication", host_lost)

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.2")
            spawner.complete("1.1")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    assert first.run().crashed
    crashed = load_state(first.run_dir)
    a = crashed.tasks["1.1"]
    assert a.phase is Phase.BUILT and not Path(a.worktree_path).exists()
    assert _on_target(project_v7, first, spawner.commits["1.1"])
    assert crashed.integration_queue == ["1.1", "1.2"]
    assert crashed.tasks["1.2"].phase is Phase.BUILT

    def resumed(engine: TicketsEngine) -> RunState:
        state = _resumed(engine)
        state.crashed, state.crash_error = False, None
        return state

    second, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=resumed(first)
    )
    summary = second.run()

    assert summary.paused and not summary.crashed, summary
    state = load_state(second.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_STORY_CHECKPOINT, "1.1")
    assert state.tasks["1.1"].phase is Phase.DONE
    assert state.tasks["1.2"].phase is Phase.BUILT
    assert not _on_target(project_v7, second, spawner.commits["1.2"])
    assert [e["story_key"] for e in _kinds(second, "resume-integrate")] == ["1.1"]

    def drive(n: int) -> None:
        del n
        for key in spawner.running():
            spawner.complete(key)

    third, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(drive), state=_resumed(second)
    )
    summary = third.run()

    assert not summary.paused and not summary.crashed, summary
    final = load_state(third.run_dir)
    assert final.finished
    assert {final.tasks[k].phase for k in ("1.1", "1.2", "1.3")} == {Phase.DONE}
    assert _landed_order(project_v7, third, spawner) == ["1.1", "1.2", "1.3"]
    assert [e["story_key"] for e in _kinds(third, "checkpoint-pause")] == ["1.1"]


@pytest.mark.parametrize("merge_strategy", ["merge", "squash"])
def test_lane_head_whose_recorded_candidate_landed_finishes_without_recomposing(
    project_v7, monkeypatch, merge_strategy
):
    """The lane composes `1.1`'s candidate (write-ahead record), advances the
    target to it, and the host is lost before `unit-merged`: `1.1` is BUILT at
    the lane head with no recorded landing, so the resume's replay pass leaves
    it to the lane. A foreign commit then lands on the target, one `[verify]`
    on `1.1`'s candidate would fail. The lane finds the recorded candidate on
    the target and finishes `1.1` as landed — no recompose, no candidate verify,
    no escalation; `1.2` behind it still composes, verifies and lands after it.
    Ablation (performed): drop the `_candidate_landed` replay in
    `WorktreeFlow.integrate_unit` — `merge` recomposes over the landed result
    and the failing verify escalates `1.1`; `squash` refuses the empty squash
    commit and escalates; this FAILS for both."""
    policy = dataclasses.replace(
        _policy(),
        scm=dataclasses.replace(_scm(2), merge_strategy=merge_strategy),
        verify=VerifyPolicy(commands=("verify",)),
    )
    monkeypatch.setattr(sys.modules[__name__], "_coord_policy", lambda max_parallel=2: policy)
    verified: list[tuple[str, bool]] = []

    def fake_verify(self: TicketsEngine, task: StoryTask, cwd: Path) -> VerifyOutcome:
        foreign = (cwd / "foreign.txt").exists()
        verified.append((task.story_key, foreign))
        if foreign and task.story_key == "1.1":
            return VerifyOutcome(ok=False, reason="foreign commit breaks 1.1")
        return VerifyOutcome(ok=True)

    monkeypatch.setattr(TicketsEngine, "_verify_integration_candidate", fake_verify)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.1")
            spawner.complete("1.2")

    first, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    real_append = first.journal.append

    def host_lost(kind: str, **fields: Any) -> None:
        if kind == "unit-merged" and fields.get("story_key") == "1.1":
            raise RuntimeError("host lost after the target advanced")
        real_append(kind, **fields)

    monkeypatch.setattr(first.journal, "append", host_lost)
    assert first.run().crashed
    crashed = load_state(first.run_dir)
    a = crashed.tasks["1.1"]
    assert a.phase is Phase.BUILT and a.integration_candidate is not None
    landed = a.integration_candidate["candidate_sha"]
    assert git(project_v7.project, "rev-parse", f"refs/heads/{crashed.target_branch}") == landed
    assert crashed.integration_queue == ["1.1", "1.2"]
    assert crashed.tasks["1.2"].phase is Phase.BUILT
    assert [e["story_key"] for e in _kinds(first, "candidate-composed")] == ["1.1"]

    (project_v7.project / "foreign.txt").write_text("foreign\n", encoding="utf-8")
    git(project_v7.project, "add", "foreign.txt")
    git(project_v7.project, "commit", "-q", "-m", "foreign commit")
    verified.clear()

    def resumed(engine: TicketsEngine) -> RunState:
        state = _resumed(engine)
        state.crashed, state.crash_error = False, None
        return state

    second, _, _ = make_coordinator(
        project_v7, tree, spawner=spawner, clock=TickClock(), state=resumed(first)
    )
    summary = second.run()

    assert not summary.paused and not summary.crashed, summary
    final = load_state(second.run_dir)
    assert final.finished
    assert {final.tasks[k].phase for k in ("1.1", "1.2")} == {Phase.DONE}
    target = f"refs/heads/{_target(second)}"
    for key in ("1.1", "1.2"):  # a squash lands the bytes, not the unit commit
        assert git(project_v7.project, "show", f"{target}:unit-{key}.txt") == f"built {key}"
    assert verify.is_ancestor(project_v7.project, landed, target)
    # `1.1` was never recomposed nor re-verified; `1.2` behind it took the
    # ordinary compose + verify on the moved target.
    assert [e["story_key"] for e in _kinds(second, "candidate-composed")] == ["1.1", "1.2"]
    assert verified == [("1.2", True)]
    assert [e["story_key"] for e in _kinds(second, "resume-unit-merge")] == ["1.1"]
    assert [e["story_key"] for e in _kinds(second, "unit-merged")] == ["1.1", "1.2"]


def test_a_landed_candidate_behind_an_unfinished_head_waits_in_the_lane(project_v7, monkeypatch):
    """Only the lane head integrates: a BUILT unit behind an unfinished head
    whose recorded candidate is (by whatever means) already on the target is
    neither integrated nor retired ahead of it. A guard for the landed-candidate
    replay of `WorktreeFlow.integrate_unit`, which the lane reaches only for its
    head."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    head_sha = git(project_v7.project, "rev-parse", f"refs/heads/{_target(engine)}")
    head = StoryTask(story_key="1.1", epic=0, phase=Phase.PENDING)
    behind = StoryTask(story_key="1.2", epic=0, phase=Phase.BUILT)
    behind.integration_candidate = {"candidate_sha": head_sha}
    engine.state.tasks.update({"1.1": head, "1.2": behind})
    engine.state.integration_queue = ["1.1", "1.2"]
    assert engine._worktree_flow._candidate_landed(behind)

    def refuse(task: StoryTask, unit: Any) -> None:  # pragma: no cover - the guard
        raise AssertionError(f"{task.story_key} integrated ahead of the lane head")

    monkeypatch.setattr(engine, "_integrate_unit", refuse)
    assert engine._integration_lane_step() == []
    assert behind.phase is Phase.BUILT
    assert engine.state.integration_queue == ["1.1", "1.2"]


def test_replay_finishes_only_the_lane_head_whose_landing_is_recorded(project_v7):
    """The replay pass takes a queued BUILT unit over from the lane only when it
    is the lane's head (stale terminal entries ahead of it aside) AND its
    landing is recorded: an unlanded head integrates through the lane, and a
    unit behind an unfinished head never lands ahead of it whatever its journal
    claims.
    Ablation (performed): drop the `_lane_head()` comparison — the unit behind
    the unfinished head is handed to the replay pass and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    done = StoryTask(story_key="1.0", epic=0, phase=Phase.DONE)
    head = StoryTask(story_key="1.1", epic=0, phase=Phase.BUILT)
    behind = StoryTask(story_key="1.2", epic=0, phase=Phase.BUILT)
    engine.state.tasks.update({"1.0": done, "1.1": head, "1.2": behind})
    engine.state.integration_queue = ["1.0", "1.1", "1.2"]
    assert engine._coordinating

    assert engine._replay_defers_to_lane(head, landing_recorded=False)
    assert not engine._replay_defers_to_lane(head, landing_recorded=True)
    assert engine._replay_defers_to_lane(behind, landing_recorded=True)
    assert engine._lane_runs_after_story(done) and engine._lane_runs_after_story(head)

    head.phase = Phase.PENDING  # an unfinished head: nothing behind it lands
    assert engine._replay_defers_to_lane(behind, landing_recorded=True)


# ------------------------------------------------- in-place adoption


def _worker_dir(spawner: FakeWorkerSpawner, key: str) -> Path:
    req = spawner.request(key)
    return runs.run_dir_for(req.project, req.run_id)


def _admin_modules(repo: Path) -> list[Path]:
    """The submodule clones git keeps under a linked worktree's admin dir."""
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return sorted((common / "worktrees").glob("*/modules"))


def test_lane_lands_a_worker_unit_whose_build_initialized_a_submodule(project_v7, tmp_path):
    """`1.1`'s worker builds its unit with a submodule initialized in the unit
    worktree (part of the recorded commit). git refuses to move such a tree, so
    the coordinator adopts it in place, under the worker run's `worktrees/`, and
    the lane lands it: the commit reaches the target, the mount is gone from
    `git worktree list` with no submodule clone left in git's admin dirs, and
    once the coordinator finishes the worker run is reclaimable.
    Ablation (performed): restore the `verify.worktree_move` into
    `<parent>/worktrees/<key>` in `adopt_worker_unit`'s in-place arm — git
    refuses the move, the worker faults, the run drains to a pause and this
    FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete("1.1", before_commit=lambda wt: _add_submodule(wt, tmp_path))

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))

    summary = engine.run()

    assert [e["error"] for e in _kinds(engine, "worker-faulted")] == []
    assert not summary.paused and not summary.crashed, summary.crash_error
    worker_dir = _worker_dir(spawner, "1.1")
    mount = unit_worktrees_dir(worker_dir) / safe_segment("1.1")
    sha = spawner.commits["1.1"]
    assert git(project_v7.project, "ls-tree", sha, "vendor/sub").split()[:2] == ["160000", "commit"]
    state = load_state(engine.run_dir)
    assert state.finished and state.tasks["1.1"].phase == Phase.DONE
    assert state.workers["1.1"]["state"] == "integrated"
    assert _on_target(project_v7, engine, sha)
    assert not unit_worktrees_dir(engine.run_dir).exists()
    assert not verify.worktree_is_registered(project_v7.project, mount)
    assert not mount.exists()
    assert _admin_modules(project_v7.project) == []
    assert not runs.worker_held(worker_dir)
    assert runs.reclaimable(worker_dir)


def test_worker_held_spares_an_in_place_mount_until_the_parent_finishes(project_v7, capsys):
    """`1.1`'s worker pauses escalated at the lane head and `1.2`'s is adopted
    BUILT behind it, in place: its mount stays under the finished `1.2` worker
    run's `worktrees/` while the coordinator pauses. While the coordinator is
    unfinished, neither the automatic reclaim (`reconcile_stale_worktrees`) nor
    `bmad-loop clean` touches that mount; once the coordinator is finished, the
    worker's reclaim removes it.
    Ablation (performed): make `runs.worker_held` return False — the reclaim
    removes the mount while the coordinator is still paused and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"), ticket_row("1.2")))
    spawner = FakeWorkerSpawner()

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.pause("1.1", "CRITICAL: the spec contradicts itself")
        if n == 4:
            spawner.complete("1.2")

    engine, _, _ = make_coordinator(project_v7, tree, spawner=spawner, clock=TickClock(on_tick))
    assert engine.run().paused
    repo = project_v7.project
    worker_dir = _worker_dir(spawner, "1.2")
    mount = unit_worktrees_dir(worker_dir) / safe_segment("1.2")
    parent = load_state(engine.run_dir)
    assert not parent.finished and parent.tasks["1.2"].phase == Phase.BUILT
    assert Path(parent.tasks["1.2"].worktree_path) == mount  # adopted in place
    assert load_state(worker_dir).finished

    reclaimed, fault = runs.reconcile_stale_worktrees(repo, repo)
    assert fault is None and mount not in reclaimed
    assert mount.is_dir() and verify.worktree_is_registered(repo, mount)

    rc = cli.cmd_clean(
        argparse.Namespace(
            project=str(repo), dry_run=False, keep=None, retain=None, hard=False, json=False
        )
    )
    assert rc == 0
    assert mount.is_dir() and verify.worktree_is_registered(repo, mount)
    assert f"held by coordinator run {engine.state.run_id}" in capsys.readouterr().err

    finished = load_state(engine.run_dir)
    finished.finished = True
    save_state(engine.run_dir, finished)

    reclaimed, fault = runs.reconcile_stale_worktrees(repo, repo)
    assert fault is None
    assert mount in reclaimed
    assert not mount.exists() and not verify.worktree_is_registered(repo, mount)
