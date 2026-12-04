"""The parallel fan-out coordinator (`TicketsEngine._coordinate`) driven end to
end through `engine.run()`: admission caps, overlap, the prerequisite and epic
holds, dispatch-ordered integration, the worker-drain pause and the
config-drift hold.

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

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeTicketTree, V7Layout, git, ticket_row
from test_tickets_engine import _builds, _MountTree, _policy

from bmad_loop import runs, verify, workerrun
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.bmadconfig import load_paths
from bmad_loop.coordinator import (
    HOLD_EPIC_BARRIER,
    HOLD_POLICY_DRIFT,
    HOLD_PREREQUISITE_PENDING,
)
from bmad_loop.coordinator_io import WorkerHandle, WorkerSpawnRequest
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import PAUSE_WORKER_DRAIN, Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.policy import Policy, ScmPolicy
from bmad_loop.tickets_engine import TicketsEngine
from bmad_loop.workspace import unit_branch_name, unit_worktrees_dir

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
      unit commit sha (also in ``commits[key]``).
    * ``die(key)`` makes the worker exit with no outcome file.

    ``liveness`` reads ``"alive"`` for a spawned worker until it is completed or
    killed, ``"dead"`` after. ``resume`` and ``stop`` record their calls
    (``resumes``, ``stops``). ``events`` is the ordered log of
    ``("spawn" | "complete" | "die", key)``."""

    def __init__(self, on_spawn: Callable[[WorkerSpawnRequest], None] | None = None) -> None:
        self.on_spawn = on_spawn
        self.requests: list[WorkerSpawnRequest] = []
        self.events: list[tuple[str, str]] = []
        self.commits: dict[str, str] = {}
        self.resumes: list[tuple[Path, str, Path, int, int]] = []
        self.stops: list[Path] = []
        self._dead: set[str] = set()  # worker run ids that exited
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
        self._next_pid += 1
        return WorkerHandle(run_id, pid=self._next_pid, proc=None)

    def liveness(self, run_dir: Path, handle: WorkerHandle | None) -> str:
        del handle
        return "dead" if run_dir.name in self._dead else "alive"

    def stop(self, run_dir: Path) -> str:
        self.stops.append(run_dir)
        return "stopped"

    # -- the test's side: play a worker run out

    def request(self, key: str) -> WorkerSpawnRequest:
        """The (latest) spawn request for ``key``."""
        return next(r for r in reversed(self.requests) if r.unit == key)

    def running(self) -> list[str]:
        """Keys spawned and neither completed nor killed, in spawn order."""
        return [r.unit for r in self.requests if r.run_id not in self._dead]

    def complete(self, key: str, phase: Phase = Phase.BUILT) -> str:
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
        self.commits[key] = sha
        self.events.append(("complete", key))
        return sha

    def die(self, key: str) -> None:
        req = self.request(key)
        runs.run_dir_for(req.project, req.run_id).mkdir(parents=True, exist_ok=True)
        self._dead.add(req.run_id)
        self.events.append(("die", key))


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


def _scm(max_parallel: int) -> ScmPolicy:
    return ScmPolicy(
        isolation="worktree",
        branch_per="story",
        merge_strategy="merge",
        delete_branch=False,
        max_parallel=max_parallel,
    )


def _coord_policy(max_parallel: int = 2) -> Policy:
    # Built directly: `policy.loads` clamps max_parallel to 1.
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
) -> tuple[TicketsEngine, MockAdapter, Digest]:
    """A tickets engine over ``layout`` reading ``tree`` (the mount's own tree
    for a unit worktree, as `make_engine`'s worktree tests route it), pinned to
    the main checkout's branch, with the fake spawner, the tick clock and a
    digest probe that matches the run's trusted digest until the test flips it."""
    main = layout.project
    paths = load_paths(main, want_tickets=True)
    run_dir = main / ".bmad-loop" / "runs" / "test-run"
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
        policy=_coord_policy(max_parallel),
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
    assert (held["head"], held["waiting"]) == ("1.1", ["1.2"])
    state = load_state(engine.run_dir)
    assert state.tasks["1.1"].phase == state.tasks["1.2"].phase == Phase.DONE
    assert state.tasks["1.1"].dispatch_seq == 1 and state.tasks["1.2"].dispatch_seq == 2
    assert _landed_order(project_v7, engine, spawner) == ["1.1", "1.2"]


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
