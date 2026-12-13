"""The v7 sweep's parallel bundle fan-out (`SweepEngine._coordinate_bundles`)
driven end to end through `engine.run()`: the admission cap, dispatch-ordered
landing, T1 bundles fanning out with the coordinator carrying each landed
bundle's ledger close and harvest, ``after`` gating on the prerequisite's
landing, the triage/close phases running before any worker, the ledger-doubt
withhold, and the sweeps that stay sequential (`coordinator-unavailable`).

The fan-out tests run on the T3 store (`project_v7_store_repo`: the store is its
own repository and the ledger is shared by every checkout) with a
`SweepBundleSpawner` standing in for the worker-run processes: a "worker" is a
real branch and worktree cut from the dispatch base, one real commit, the
bundle's close written into the shared ledger under the coordinator's operation
id, a persisted worker `RunState` and a real `worker-outcome.json`, so
adoption, the integration lane and the merge onto the target all run for real.
The parent's only scripted session is the triage. Zero LLM tokens, no tmux, no
real processes.

The shared-store ledger tests cover what the coordinator owns for its workers:
a deferred bundle's reopen, harvest carry and publish in the integration lane,
the one ledger store commit held for the cycle's zero-in-flight barrier, and a
resume that settles worker-held bundles and an owed publish before its cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import git, triage_effect, write_ledger
from test_coordinator_engine import Digest, FakeWorkerSpawner, TickClock
from test_sweep import (
    QUIET,
    _bw_dev_effect,
    _records,
    _v7_paths,
    ledger_entries,
    make_sweep,
    triage_result,
    wt_bundle_dev,
)

from bmad_loop import artifact_publication, deferredwork, runs
from bmad_loop import sweep as sweep_mod
from bmad_loop import ticketstore, verify, workerrun
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.coordinator import HOLD_PREREQUISITE_PENDING
from bmad_loop.engine import RunStopped, _run_depth
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.policy import (
    DevPolicy,
    GatesPolicy,
    ParallelPolicy,
    Policy,
    ReviewPolicy,
    ScmPolicy,
)
from bmad_loop.runs import STOP_REQUEST_FILE
from bmad_loop.sweep import Bundle, SweepEngine
from bmad_loop.workspace import unit_branch_name, unit_worktrees_dir

_GRANTS = "grants-digest"

# ------------------------------------------------------------------ fakes


class SweepBundleSpawner(FakeWorkerSpawner):
    """`FakeWorkerSpawner` whose worker runs are sweep bundle workers:
    ``complete_bundle(key, phase)`` leaves what a sweep worker that built (or
    deferred) its bundle leaves behind. A BUILT bundle gets a real worktree and
    branch cut from the request's ``base``, one commit adding ``unit-<key>.txt``,
    and its ids closed in the shared ledger under the coordinator's operation id
    (as `_close_bundle_ledger_when_spec_status` writes it in a worker); a
    DEFERRED one never mounted. Either way the worker `RunState` is saved
    finished and its ``worker-outcome.json`` written.

    ``paths`` is the coordinator's project; with ``ledger_in_checkout`` (T1, the
    code repository tracks the ledger) the close is written into the unit
    worktree's own ledger copy and left out of the unit commit, as a T1 worker's
    ``finalize_commit`` leaves it (`SweepEngine._unit_commit_excluded_paths`):
    the coordinator's post-merge carry files it on the target."""

    def __init__(self, paths: ProjectPaths, *, ledger_in_checkout: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.paths = paths
        self.ledger_in_checkout = ledger_in_checkout

    def close_early(self, key: str) -> None:
        """What a running shared-store worker writes once its dev session is
        accepted, long before its code lands: its bundle's ids closed in the one
        shared ledger under the coordinator's operation id."""
        req = self.request(key)
        parent = load_state(runs.run_dir_for(req.project, req.parent_run_id))
        deferredwork.mark_done_many_reopenable(
            self.paths.deferred_work,
            list(parent.tasks[key].dw_ids),
            "2026-12-08",
            runs.bundle_close_note(key),
            runs.bundle_close_operation_id(req.parent_run_id, key),
        )

    def complete_bundle(
        self,
        key: str,
        phase: Phase = Phase.BUILT,
        *,
        close_ledger: bool = False,
        harvest: dict | None = None,
        before_commit: Callable[[Path], None] | None = None,
    ) -> str | None:
        """Play ``key``'s worker out to ``phase``. ``before_commit(worktree)``,
        when given, runs in a BUILT bundle's worktree just before its unit
        commit stages everything, so what it writes is part of that commit (two
        bundles writing the same line conflict when composed). On a DEFERRED bundle,
        ``close_ledger`` leaves what a shared-store worker that accepted its dev
        session and then deferred leaves: its ids closed in the shared ledger
        under the coordinator's operation id, with ``bundle_closes_intended``
        recorded (a worker defer leaves the reopen to its coordinator). On
        either phase ``harvest`` is one ``harvested_deferrals`` record the
        coordinator carries."""
        req = self.request(key)
        project = req.project
        parent = load_state(runs.run_dir_for(project, req.parent_run_id))
        dw_ids = list(parent.tasks[key].dw_ids)
        worker_dir = runs.run_dir_for(project, req.run_id)
        worker_dir.mkdir(parents=True, exist_ok=True)
        task = StoryTask(
            story_key=key,
            epic=0,
            phase=phase,
            dw_ids=dw_ids,
            baseline_commit=req.base,
            dispatch_base=req.base,
        )
        sha: str | None = None
        if phase is Phase.BUILT:
            worktree = unit_worktrees_dir(worker_dir) / safe_segment(key)
            branch = unit_branch_name(req.run_id, key, "story")
            verify.worktree_add(project, worktree, branch, base=req.base, create=True)
            # the pre-execution artifact baseline a worker's mount open captures
            artifact_publication.capture(task, self.paths)
            (worktree / f"unit-{key}.txt").write_text(f"built {key}\n", encoding="utf-8")
            ledger = self.paths.deferred_work
            if self.ledger_in_checkout:
                ledger = worktree / ledger.relative_to(self.paths.repo_root)
            deferredwork.mark_done_many_reopenable(
                ledger,
                dw_ids,
                "2026-12-08",
                runs.bundle_close_note(key),
                runs.bundle_close_operation_id(req.parent_run_id, key),
            )
            if before_commit is not None:
                before_commit(worktree)
            git(worktree, "add", "-A")
            if self.ledger_in_checkout:
                # the T1 worker's unit commit leaves the ledger out; its close
                # stays on disk in the worktree copy
                git(
                    worktree, "reset", "-q", req.base, "--", ledger.relative_to(worktree).as_posix()
                )
            git(worktree, "commit", "-q", "-m", f"build {key}")
            sha = git(worktree, "rev-parse", "HEAD")
            task.bundle_closes_intended = list(dw_ids)
            if harvest is not None:
                task.harvested_deferrals = [dict(harvest)]
            # The accepted-result authority a real worker binds (`bind_publication`):
            # the artifacts live in the shared store, so no source is bound.
            task.artifact_acceptance_identity = f"{req.run_id}:{key}"
            task.artifact_source_digests = {}
            task.artifact_tracked_source_oids = {}
            task.artifact_payload = {}
            task.commit_sha = sha
            task.branch = branch
            task.worktree_path = str(worktree)
            task.worktree_identity = root_identity_record(worktree)
            self.commits[key] = sha
        else:
            task.defer_reason = "verify failed"
            if close_ledger:
                deferredwork.mark_done_many_reopenable(
                    self.paths.deferred_work,
                    dw_ids,
                    "2026-12-08",
                    runs.bundle_close_note(key),
                    runs.bundle_close_operation_id(req.parent_run_id, key),
                )
                task.bundle_closes_intended = list(dw_ids)
        if phase is not Phase.BUILT and harvest is not None:
            task.harvested_deferrals = [dict(harvest)]
        state = RunState(
            run_id=req.run_id,
            project=str(project),
            started_at="now",
            run_type="sweep",
            store_topology=dict(parent.store_topology),
            initiative=parent.initiative,
            initiative_folder=parent.initiative_folder,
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
        self.events.append(("complete", key))
        return sha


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
    """The fake spawner's pids are made up: never probe the real process table."""
    monkeypatch.setattr("bmad_loop.coordinator_io._recorded_pid_alive", lambda pid, identity: False)


def _policy(max_parallel: int = 2, parallel: ParallelPolicy | None = None) -> Policy:
    return Policy(
        parallel=parallel or ParallelPolicy(),
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        review=ReviewPolicy(enabled=False),
        dev=DevPolicy(skill="bmad-dev-auto"),
        scm=ScmPolicy(
            isolation="worktree",
            branch_per="story",
            merge_strategy="merge",
            max_parallel=max_parallel,
            rollback_on_failure=True,
            delete_branch=False,
        ),
    )


def _bundle(name: str, *ids: str, after: tuple[str, ...] = ()) -> dict:
    b: dict = {"name": name, "dw_ids": list(ids), "intent": f"fix {name}"}
    if after:
        b["after"] = list(after)
    return b


def _store_ledger(v7, ids: tuple[str, ...]):
    """The T3 store with ``ids`` open in a ledger committed in its own
    repository. Returns the paths and the store topology."""
    store = v7.output_folder
    paths = _v7_paths(v7)
    write_ledger(paths, dict.fromkeys(ids, "open"), commit=False)
    git(store, "add", "-A")
    git(store, "commit", "-q", "-m", "ledger")
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T3"
    return paths, topology


def _coordinator(
    paths: ProjectPaths,
    topology,
    bundles: list[dict],
    *,
    spawner: FakeWorkerSpawner,
    clock: TickClock,
    max_parallel: int = 2,
    script: tuple = (),
    parallel: ParallelPolicy | None = None,
) -> SweepEngine:
    """A v7 sweep whose triage returns ``bundles`` over their ids, fanning out
    through ``spawner`` with ``clock`` as its tick sleep, its config and grant
    digests matching the run's trusted ones."""
    ids = [i for b in bundles for i in b["dw_ids"]]
    digest = Digest("")
    engine, _ = make_sweep(
        paths,
        [triage_effect(triage_result(ids, bundles=bundles)), *script],
        policy=_policy(max_parallel, parallel),
        store_topology=topology.to_dict(),
        worker_spawner=spawner,
        coordinator_sleep=clock,
        digest_probe=digest,
        grants_probe=lambda: _GRANTS,
    )
    _trust(engine, digest)
    return engine


def _trust(engine: SweepEngine, digest: Digest) -> None:
    """Make the run's config and grant digests match the probes': no drift."""
    digest.value = engine.state.trusted_config_digest
    runs.write_trusted_grants_digest(engine.paths.project, engine.state.run_id, _GRANTS)


def _resume(
    paths: ProjectPaths,
    engine: SweepEngine,
    *,
    spawner: FakeWorkerSpawner,
    clock: TickClock,
    script: tuple = (),
    state: RunState | None = None,
) -> tuple[SweepEngine, MockAdapter]:
    """A fresh engine over ``engine``'s persisted state (or ``state``), as
    `bmad-loop resume` builds it: pause and stop cleared, the journal reopened
    off disk, the same spawner, policy and digest probes."""
    if state is None:
        state = load_state(engine.run_dir)
    state.clear_pause()
    state.stopped = False
    adapter = MockAdapter(list(script))
    resumed = SweepEngine(
        paths=paths,
        policy=engine.policy,
        adapter=adapter,
        run_dir=engine.run_dir,
        journal=Journal(engine.run_dir),
        state=state,
        worker_spawner=spawner,
        coordinator_sleep=clock,
        digest_probe=Digest(state.trusted_config_digest),
        grants_probe=lambda: _GRANTS,
    )
    return resumed, adapter


def _key(name: str) -> str:
    return f"dw-{name}"


A, B, C = "fix-a", "fix-b", "fix-c"
KA, KB, KC = _key(A), _key(B), _key(C)


def _dispatched(engine: SweepEngine) -> list[str]:
    return [r["story_key"] for r in _records(engine, "worker-dispatched")]


def _on_target(paths: ProjectPaths, engine: SweepEngine, sha: str) -> bool:
    return verify.is_ancestor(paths.repo_root, sha, f"refs/heads/{engine.state.target_branch}")


# ------------------------------------------------------------------ tests


def test_sweep_fans_out_up_to_max_parallel(project_v7_store_repo):
    """Three independent bundles at `max_parallel = 2`: two workers are spawned
    before any completes, the third only once the first landed and freed its
    slot. All three land DONE on the target and their ids are closed.
    Ablation (performed): drop the in-flight / free-slot cap check in
    `SweepEngine._admit` -> FAILED (admission dispatches the third bundle with
    both slots held and `_dispatch_worker`'s backstop crashes the run: "no free
    worker slot")."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2", "DW-3"))
    spawner = SweepBundleSpawner(paths)
    peak: list[int] = []

    def on_tick(n: int) -> None:
        peak.append(len(spawner.running()))
        if n == 3:
            spawner.complete_bundle(KA)
        if n == 6:
            for key in spawner.running():
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2"), _bundle(C, "DW-3")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:4] == [
        ("spawn", KA),
        ("spawn", KB),
        ("complete", KA),
        ("spawn", KC),
    ]
    assert max(peak) == 2
    assert _dispatched(engine) == [KA, KB, KC]
    state = load_state(engine.run_dir)
    assert {k: state.tasks[k].phase for k in (KA, KB, KC)} == dict.fromkeys(
        (KA, KB, KC), Phase.DONE
    )
    assert all(_on_target(paths, engine, sha) for sha in spawner.commits.values())
    entries = ledger_entries(paths)
    assert not any(entries[i].open for i in ("DW-1", "DW-2", "DW-3"))


def test_sweep_bundles_land_in_dispatch_order_when_completion_inverted(project_v7_store_repo):
    """Two independent bundles whose workers finish in reverse dispatch order:
    the second completes first, yet the lane holds it until the first lands, so
    `unit-merged` rows and the target's first-parent history both follow
    dispatch order.
    Ablation (performed): enqueue each dispatched unit at the HEAD of the
    integration queue (`Engine._enqueue_for_integration`) -> FAILED (`unit-merged`
    lands the second bundle first)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete_bundle(KB)
        if n == 4:
            spawner.complete_bundle(KA)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [e for e in spawner.events if e[0] == "complete"] == [
        ("complete", KB),
        ("complete", KA),
    ]
    assert _dispatched(engine) == [KA, KB]
    assert [r["story_key"] for r in _records(engine, "unit-merged")] == [KA, KB]
    # the target's own history agrees: a's commit is in b's landing's first parent
    target = f"refs/heads/{engine.state.target_branch}"
    first_parents = git(paths.repo_root, "rev-list", "--first-parent", target).splitlines()
    landed_a = next(
        rev
        for rev in reversed(first_parents)
        if verify.is_ancestor(paths.repo_root, spawner.commits[KA], rev)
    )
    assert not verify.is_ancestor(paths.repo_root, spawner.commits[KB], landed_a)
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE


def _write_shared_line(text: str) -> Callable[[Path], None]:
    """A ``before_commit`` hook writing ``text`` as the first line of
    ``shared.txt`` (created from nothing in each bundle), so two bundles given
    different texts conflict on the same line when composed."""

    def write(worktree: Path) -> None:
        (worktree / "shared.txt").write_text(f"{text}\n", encoding="utf-8")

    return write


def test_sweep_candidate_conflict_drains_and_pauses_today(project_v7_store_repo):
    """Characterization of a bundle content conflict with re-cut off (the default
    `[parallel] recut_attempts = 0`), on the shared store. Bundles a and b both
    write the first line of `shared.txt`. a lands first. b's candidate then
    conflicts while c still runs, so b escalates (`story-escalated`, ESCALATED)
    and its early ledger close is reopened. Its lane pause starts a ``pause``
    drain that freezes the lane. The drain waits for c (adopted BUILT, not
    landed), then the run pauses once on b's content conflict. No `unit-recut`
    row is journaled. This test pins today's behavior and must pass unchanged
    with re-cut off."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2", "DW-3"))
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete_bundle(KA, before_commit=_write_shared_line("from a"))
        if n == 5:
            spawner.complete_bundle(KB, before_commit=_write_shared_line("from b"))
        if n == 8:
            spawner.complete_bundle(KC)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2"), _bundle(C, "DW-3")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert _dispatched(engine) == [KA, KB, KC]
    assert spawner.events.index(("spawn", KC)) < spawner.events.index(("complete", KB))
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == Phase.DONE
    assert state.tasks[KB].phase == Phase.ESCALATED
    # the lane stays frozen under the pause: c is adopted but not landed
    assert state.tasks[KC].phase == Phase.BUILT
    assert state.workers[KC]["state"] == "built"
    assert _on_target(paths, engine, spawner.commits[KA])
    assert not _on_target(paths, engine, spawner.commits[KB])
    assert not _on_target(paths, engine, spawner.commits[KC])
    [escalated] = _records(engine, "story-escalated")
    assert escalated["story_key"] == KB
    assert "content conflict against the target" in escalated["reason"]
    [started] = _records(engine, "drain-started")
    assert (started["reason"], started["story_key"]) == ("pause", KB)
    [lane] = _records(engine, "drain-lane-paused")
    assert (lane["stage"], lane["story_key"]) == ("escalation", KB)
    assert (state.paused_stage, state.paused_story_key) == ("escalation", KB)
    assert "content conflict against the target" in (state.paused_reason or "")
    assert len(_records(engine, "run-paused")) == 1
    assert _records(engine, "unit-recut") == []
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open
    assert entries["DW-2"].open  # the escalated bundle's early close is reopened


def _t1_harvest(key: str, title: str) -> dict:
    """One distinct ``harvested_deferrals`` record for bundle ``key``."""
    return {
        "origin": f"spec-deferred plan-{key}.md",
        "title": title,
        "reason": f"found while fixing {key}",
        "location": "src/retry.py:88",
        "severity": "low",
        "source_spec": f"plan-{key}.md",
    }


def test_t1_ledger_bundles_fan_out_and_the_lane_carries_their_ledger_writes(project_v7):
    """Under layout T1 the code repository tracks the ledger, and a worker leaves
    it out of its unit commit (DW-692): two independent bundles at
    `max_parallel = 2` both spawn before either completes, with no
    `admission-held` row naming ``ledger-in-checkout``. Each lands DONE in
    dispatch order, and the coordinator's post-merge carry files its close and
    its one harvested finding on the target: DW-1 and DW-2 `done`, each finding
    filed once under its own id, and the main checkout's ledger committed.
    Ablation (performed): restore the `_ledger_in_checkout() and _pending_work()`
    hold in `SweepEngine._admit` -> FAILED (the second worker spawns only after
    the first completes). Ablation (performed): drop the
    `mark_done_many_reopenable` close from `SweepEngine._carry_isolated_ledger_writes`
    -> FAILED (DW-1 and DW-2 stay open in the main ledger)."""
    paths = _v7_paths(project_v7)
    write_ledger(paths, {"DW-1": "open", "DW-2": "open"})
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T1"
    spawner = SweepBundleSpawner(paths, ledger_in_checkout=True)
    harvests = {
        KA: _t1_harvest(KA, "The retry cap should be configurable"),
        KB: _t1_harvest(KB, "The backoff base should be configurable"),
    }
    peak: list[int] = []

    def on_tick(n: int) -> None:
        peak.append(len(spawner.running()))
        if n >= 2:
            for key in spawner.running():
                spawner.complete_bundle(key, harvest=harvests[key])

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events[:2] == [("spawn", KA), ("spawn", KB)]
    assert max(peak) == 2
    holds = [r for r in _records(engine, "admission-held") if r["reason"] == "ledger-in-checkout"]
    assert holds == []
    assert [r["story_key"] for r in _records(engine, "unit-merged")] == [KA, KB]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE
    assert all(_on_target(paths, engine, sha) for sha in spawner.commits.values())
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open and not entries["DW-2"].open
    filed = {
        title: [i for i, e in entries.items() if e.title == title]
        for title in (h["title"] for h in harvests.values())
    }
    assert all(len(ids) == 1 for ids in filed.values()), filed
    assert len({ids[0] for ids in filed.values()}) == 2
    ledger_rel = paths.deferred_work.relative_to(paths.repo_root).as_posix()
    assert git(paths.repo_root, "status", "--porcelain", "--", ledger_rel) == ""


def _t1_close_carry_crashed(
    project_v7, *, today: str | None = None
) -> tuple[ProjectPaths, SweepEngine, str]:
    """A T1 sweep whose one bundle landed, then the close carry's commit undone
    (``reset --mixed`` of the carry commit): the state a coordinator crash between
    ``mark_done_many_reopenable`` and ``commit_paths`` leaves — DW-1 ``done`` on
    the main ledger's disk, HEAD and the index still holding it open. ``today``
    pins the engine's date before the run. Returns the paths, the engine and the
    ledger's repo-relative path."""
    paths = _v7_paths(project_v7)
    write_ledger(paths, {"DW-1": "open"})
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T1"
    spawner = SweepBundleSpawner(paths, ledger_in_checkout=True)

    def on_tick(n: int) -> None:
        if n >= 2:
            for key in spawner.running():
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(on_tick)
    )
    if today is not None:
        engine._today = lambda: today
    summary = engine.run()
    assert not summary.paused and not summary.crashed, summary.crash_error
    repo = paths.repo_root
    ledger_rel = paths.deferred_work.relative_to(repo).as_posix()
    close_subject = f"chore(deferred-work): close {KA}'s bundle ids"
    assert git(repo, "log", "-1", "--format=%s") == close_subject  # premise
    git(repo, "reset", "-q", "HEAD~1")
    assert git(repo, "status", "--porcelain", "--", ledger_rel) != ""
    assert not ledger_entries(paths)["DW-1"].open
    assert KA in engine.state.workers  # premise: landed from a worker run
    return paths, engine, ledger_rel


def test_t1_close_carry_replay_commits_the_uncommitted_close(project_v7):
    """Under T1 the close carry is the only committer of a worker bundle's close
    (DW-692), so a replay whose flips find nothing left to do still commits the
    close an earlier pass flipped but never committed, once the ledger proves to
    be HEAD plus exactly that close: the ledger ends clean with DW-1 ``done`` in
    HEAD, and no ``sweep-bundle-close-carry-uncommitted`` row.
    Ablation (performed): drop the `_commit_replayed_bundle_close` arm from
    `SweepEngine._carry_isolated_ledger_writes` -> FAILED (the ledger stays dirty)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    before = git(repo, "rev-parse", "HEAD")

    engine._carry_isolated_ledger_writes(engine.state.tasks[KA])

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before
    assert git(repo, "log", "-1", "--format=%s") == f"chore(deferred-work): close {KA}'s bundle ids"
    committed = git(repo, "show", f"HEAD:{ledger_rel}")
    assert not deferredwork.parse_ledger(committed)[0].open
    assert _records(engine, "sweep-bundle-close-carry-uncommitted") == []


def test_t1_close_carry_replay_refuses_a_foreign_edit(project_v7):
    """The same replay over a ledger that holds more than this bundle's close (an
    operator's line beside it) commits nothing: the ledger stays dirty with the
    edit, HEAD does not move, and `sweep-bundle-close-carry-uncommitted` names the
    reason in ``error``.
    Ablation (performed): drop the `file_holds_content` / index proof (commit on
    any difference from HEAD) -> FAILED (the foreign edit is committed)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    with paths.deferred_work.open("a", encoding="utf-8") as fh:
        fh.write("\n- operator note: not this bundle's\n")
    before = git(repo, "rev-parse", "HEAD")

    engine._carry_isolated_ledger_writes(engine.state.tasks[KA])

    assert git(repo, "rev-parse", "HEAD") == before
    assert git(repo, "status", "--porcelain", "--", ledger_rel) != ""
    assert "operator note" in paths.deferred_work.read_text(encoding="utf-8")
    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert "holds more than this bundle's close" in rows[0]["error"]


def test_t1_close_carry_replay_on_a_later_day_commits_the_close(project_v7):
    """The close carry persists its date before its first write
    (``bundle_close_carry_date``), so a replay on a later day proves the close
    that carry wrote and commits it, rather than refusing a close dated
    yesterday.
    Ablation (performed): build the replay proof's expected close with
    `self._today()` -> FAILED (the ledger stays dirty and
    `sweep-bundle-close-carry-uncommitted` is journaled)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7, today="2099-01-01")
    repo = paths.repo_root
    task = engine.state.tasks[KA]
    assert task.bundle_close_carry_date == "2099-01-01"  # premise: persisted
    assert load_state(engine.run_dir).tasks[KA].bundle_close_carry_date == "2099-01-01"
    engine._today = lambda: "2099-01-02"

    engine._carry_isolated_ledger_writes(task)

    assert task.bundle_close_carry_date == "2099-01-01"
    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "log", "-1", "--format=%s") == f"chore(deferred-work): close {KA}'s bundle ids"
    assert _records(engine, "sweep-bundle-close-carry-uncommitted") == []


def test_t1_close_carry_commit_failure_raises_and_the_replay_commits_the_close(
    project_v7, monkeypatch
):
    """Under T1 the close carry is the close's only committer, so a ``GitError``
    from its commit is journaled and RAISED instead of swallowed: the caller never
    latches the carry, and the replay commits the close alone once git works.
    Ablation (performed): drop the re-raise from
    `SweepEngine._commit_bundle_close_carry` -> FAILED (the carry returns, so a
    resume would never retry the commit)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    git(repo, "checkout", "-q", "--", ledger_rel)
    assert ledger_entries(paths)["DW-1"].open  # premise: the close is owed again
    before = git(repo, "rev-parse", "HEAD")
    real_commit_paths = verify.commit_paths

    def failing_commit_paths(*args, **kwargs):
        raise verify.GitError("git commit failed: pre-commit hook rejected")

    monkeypatch.setattr(verify, "commit_paths", failing_commit_paths)
    task = engine.state.tasks[KA]

    with pytest.raises(verify.GitError, match="pre-commit hook rejected"):
        engine._carry_isolated_ledger_writes(task)

    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert not ledger_entries(paths)["DW-1"].open
    assert git(repo, "rev-parse", "HEAD") == before

    monkeypatch.setattr(verify, "commit_paths", real_commit_paths)
    engine._carry_isolated_ledger_writes(task)

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before
    names = git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert names == [ledger_rel]


def test_t1_close_carry_replay_proof_read_fault_raises_and_a_later_replay_commits(
    project_v7, monkeypatch
):
    """A git fault while the replay proves the close (HEAD's blob unreadable) is
    no proof of a foreign edit: `_commit_replayed_bundle_close` journals
    `sweep-bundle-close-carry-uncommitted` and RAISES, so the caller never
    latches ``isolated_ledger_carried``, and the next replay commits the close
    once git reads again.
    Ablation (performed): journal the fault and return instead of raising ->
    FAILED (the carry returns, so the caller would latch an uncommitted close)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    before = git(repo, "rev-parse", "HEAD")
    real_read = verify.file_bytes_at_revision

    def failing_read(*args, **kwargs):
        raise verify.GitError("git cat-file blob timed out")

    monkeypatch.setattr(verify, "file_bytes_at_revision", failing_read)
    task = engine.state.tasks[KA]

    with pytest.raises(verify.GitError, match="timed out"):
        engine._carry_isolated_ledger_writes(task)

    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert "could not read" in rows[0]["error"]
    assert git(repo, "rev-parse", "HEAD") == before

    monkeypatch.setattr(verify, "file_bytes_at_revision", real_read)
    engine._carry_isolated_ledger_writes(task)

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before
    assert not deferredwork.parse_ledger(git(repo, "show", f"HEAD:{ledger_rel}"))[0].open


def test_t1_close_carry_replay_resolve_fault_raises_and_a_later_replay_commits(
    project_v7, monkeypatch
):
    """An OS fault while the replay resolves the main ledger is no proof the
    ledger sits outside the repo: `_commit_replayed_bundle_close` journals
    `sweep-bundle-close-carry-uncommitted` and RAISES, so the caller never
    latches ``isolated_ledger_carried``, and the next replay commits the close.
    Ablation (performed): fold the resolve ``OSError`` back into the silent
    outside-the-repo return -> FAILED (no raise, no row, the close uncommitted)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    before = git(repo, "rev-parse", "HEAD")
    ledger = paths.deferred_work
    real_resolve = Path.resolve

    def failing_resolve(self, *args, **kwargs):
        if self == ledger:
            raise OSError(64, "The specified network name is no longer available")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    task = engine.state.tasks[KA]

    with pytest.raises(verify.GitError, match="no longer available"):
        engine._commit_replayed_bundle_close(task, ledger)

    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert "could not resolve" in rows[0]["error"]
    assert git(repo, "rev-parse", "HEAD") == before

    monkeypatch.setattr(Path, "resolve", real_resolve)
    engine._carry_isolated_ledger_writes(task)

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before
    assert not deferredwork.parse_ledger(git(repo, "show", f"HEAD:{ledger_rel}"))[0].open


def test_t1_close_carry_transient_refusal_stays_retryable(project_v7, monkeypatch):
    """Where the close carry is the close's sole committer, a transient
    ``target-unreadable`` publication refusal is not a refusal: the ledger goes
    to `commit_paths`, whose ``GitError`` is journaled
    `sweep-bundle-close-carry-uncommitted` and RAISED (no
    `sweep-bundle-close-carry-refused` row), and once the commit works the same
    carry commits the close.
    Ablation (performed): drop the ``target-unreadable`` sole-committer filter
    from `SweepEngine._commit_bundle_close_carry` -> FAILED (the carry refuses
    and returns with the close uncommitted)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    git(repo, "checkout", "-q", "--", ledger_rel)
    assert ledger_entries(paths)["DW-1"].open  # premise: the close is owed again
    before = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(
        sweep_mod, "_publication_refusal", lambda path, family: ("target-unreadable", "EACCES")
    )
    real_commit_paths = verify.commit_paths

    def failing_commit_paths(*args, **kwargs):
        raise verify.GitError("no exact commit operand remains: EACCES")

    monkeypatch.setattr(verify, "commit_paths", failing_commit_paths)
    task = engine.state.tasks[KA]

    with pytest.raises(verify.GitError, match="EACCES"):
        engine._carry_isolated_ledger_writes(task)

    assert _records(engine, "sweep-bundle-close-carry-refused") == []
    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert git(repo, "rev-parse", "HEAD") == before

    monkeypatch.setattr(verify, "commit_paths", real_commit_paths)
    engine._carry_isolated_ledger_writes(task)

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before


def test_t1_close_carry_raises_when_git_will_not_stage_the_ledger(project_v7):
    """An ``assume-unchanged`` flag on the tracked ledger hides the flipped
    ``done`` from `git add`, so `commit_paths` reports nothing to commit while
    HEAD still holds DW-1 open. Where the close carry is the sole committer it
    journals `sweep-bundle-close-carry-uncommitted` naming the flag and RAISES
    rather than returning as if the close landed; with the flag cleared the replay
    commits it, and a later commit with nothing owed (HEAD already holds the
    ledger) returns quietly.
    Ablation (performed): drop the `_require_ledger_in_head` check from
    `SweepEngine._commit_bundle_close_carry` -> FAILED (the carry returns with
    HEAD still holding DW-1 open)."""
    paths, engine, ledger_rel = _t1_close_carry_crashed(project_v7)
    repo = paths.repo_root
    git(repo, "checkout", "-q", "--", ledger_rel)
    git(repo, "update-index", "--assume-unchanged", "--", ledger_rel)
    before = git(repo, "rev-parse", "HEAD")
    task = engine.state.tasks[KA]

    with pytest.raises(verify.GitError, match="assume-unchanged"):
        engine._carry_isolated_ledger_writes(task)

    rows = _records(engine, "sweep-bundle-close-carry-uncommitted")
    assert [(r["story_key"], r["dw_ids"]) for r in rows] == [(KA, ["DW-1"])]
    assert "assume-unchanged" in rows[0]["error"]
    assert git(repo, "rev-parse", "HEAD") == before
    assert deferredwork.parse_ledger(git(repo, "show", f"HEAD:{ledger_rel}"))[0].open

    git(repo, "update-index", "--no-assume-unchanged", "--", ledger_rel)
    engine._carry_isolated_ledger_writes(task)

    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""
    assert git(repo, "rev-parse", "HEAD~1") == before
    committed = git(repo, "rev-parse", "HEAD")
    engine._commit_bundle_close_carry(task, paths.deferred_work, ["DW-1"])
    assert git(repo, "rev-parse", "HEAD") == committed
    assert len(_records(engine, "sweep-bundle-close-carry-uncommitted")) == 1


def test_dependent_bundle_dispatches_on_the_prerequisites_landed_base(project_v7_store_repo):
    """Bundle b runs `after` bundle a: b is held (`admission-held`,
    `prerequisite-pending`) while a builds, and dispatched only once a landed,
    on the target head a's landing left (its spawn request `base` and its
    `worker-dispatched` `dispatch_base`), never on a's dispatch base.
    Ablation (performed): make `_bundle_prerequisites` report a pending
    prerequisite as met (`pending = True` -> nothing) -> FAILED (b is spawned
    beside a before a completes)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    target = "refs/heads/" + verify.current_branch(paths.repo_root)
    heads_at_spawn: dict[str, str] = {}

    def on_spawn(req) -> None:
        heads_at_spawn[req.unit] = verify.rev_parse_revision(paths.repo_root, target)

    spawner = SweepBundleSpawner(paths, on_spawn=on_spawn)

    def on_tick(n: int) -> None:
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2", after=(A,))],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events == [
        ("spawn", KA),
        ("complete", KA),
        ("spawn", KB),
        ("complete", KB),
    ]
    holds = [
        r["story_key"]
        for r in _records(engine, "admission-held")
        if r["reason"] == HOLD_PREREQUISITE_PENDING
    ]
    assert holds == [KB]
    base_a, base_b = spawner.request(KA).base, spawner.request(KB).base
    assert base_b != base_a
    assert base_b == heads_at_spawn[KB]
    assert verify.is_ancestor(paths.repo_root, spawner.commits[KA], base_b)
    dispatched = {r["story_key"]: r["dispatch_base"] for r in _records(engine, "worker-dispatched")}
    assert dispatched == {KA: base_a, KB: base_b}
    state = load_state(engine.run_dir)
    assert state.tasks[KB].dispatch_base == base_b
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE


def test_dependent_skipped_when_prerequisite_deferred_under_coordination(project_v7_store_repo):
    """Bundle b runs `after` bundle a, and a's worker defers it: b's prerequisite
    never lands, so b gets exactly one `sweep-bundle-prerequisite-unmet` row
    naming a, is never spawned and never registers a task, and its id stays
    open (as does a's).
    Ablation (performed): make `_bundle_prerequisites` treat a terminal
    prerequisite as landed whatever its phase (drop the `phase != DONE` arm)
    -> FAILED (b is spawned after a deferred)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key, Phase.DEFERRED if key == KA else Phase.BUILT)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2", after=(A,))],
        spawner=spawner,
        clock=TickClock(on_tick),
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events == [("spawn", KA), ("complete", KA)]
    unmet = _records(engine, "sweep-bundle-prerequisite-unmet")
    assert [(r["name"], r["dw_ids"], r["after"]) for r in unmet] == [(B, ["DW-2"], [A])]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == Phase.DEFERRED
    assert KB not in state.tasks
    entries = ledger_entries(paths)
    assert entries["DW-1"].open and entries["DW-2"].open


def test_triage_and_close_resolved_never_run_with_workers_in_flight(project_v7_store_repo):
    """A repeating sweep's per-cycle phases run only with no worker in flight:
    cycle 1's triage and already-resolved close are journaled before the first
    `worker-dispatched`, and cycle 2's triage session starts only after every
    cycle-1 bundle landed (no worker running, nothing in flight or queued for
    the lane when it runs).
    Ablation (performed): have `_coordinate_bundles` return right after the
    first admission round (`_admit()` in place of the `_coordinate()` wait)
    -> FAILED (cycle 2's triage runs with both cycle-1 workers still running
    and in flight)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2", "DW-3", "DW-4"))
    spawner = SweepBundleSpawner(paths)
    seen_at_triage: list[tuple[list[str], list[str], list[str]]] = []
    holder: list[SweepEngine] = []
    cycle2 = triage_result(["DW-4"], skip=[{"id": "DW-4", "reason": "later"}])

    def second_triage(spec):
        engine = holder[0]
        seen_at_triage.append(
            (
                spawner.running(),
                list(engine.state.in_flight_keys()),
                [k for k in engine.state.integration_queue if not engine.state.tasks[k].terminal],
            )
        )
        return triage_effect(cycle2)(spec)

    def on_tick(n: int) -> None:
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key)

    bundles = [_bundle(A, "DW-1"), _bundle(B, "DW-2")]
    holder_digest = Digest("")
    engine, _ = make_sweep(
        paths,
        [
            triage_effect(
                triage_result(
                    ["DW-1", "DW-2", "DW-3", "DW-4"],
                    bundles=bundles,
                    already_resolved=[{"id": "DW-3", "evidence": "fixed"}],
                    skip=[{"id": "DW-4", "reason": "later"}],
                )
            ),
            second_triage,
        ],
        policy=_policy(2),
        store_topology=topology.to_dict(),
        worker_spawner=spawner,
        coordinator_sleep=TickClock(on_tick),
        digest_probe=holder_digest,
        grants_probe=lambda: _GRANTS,
        repeat=True,
        max_cycles=2,
    )
    _trust(engine, holder_digest)
    holder.append(engine)

    summary = engine.run()

    # cycle 2's triage ran with no worker running, nothing in flight or unlanded
    assert seen_at_triage == [([], [], [])]
    assert not summary.paused and not summary.crashed, summary.crash_error
    kinds = [e["kind"] for e in engine.journal.entries()]
    first_dispatch = kinds.index("worker-dispatched")
    assert kinds.index("sweep-triage-result") < first_dispatch
    assert kinds.index("sweep-resolved-closed") < first_dispatch
    triage_starts = [
        i
        for i, e in enumerate(engine.journal.entries())
        if e["kind"] == "session-start" and e.get("role") == "triage"
    ]
    assert len(triage_starts) == 2
    merged = [i for i, k in enumerate(kinds) if k == "unit-merged"]
    assert len(merged) == 2 and max(merged) < triage_starts[1]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE


def test_coordinated_planning_reserves_each_resolved_key(project_v7_store_repo):
    """`dw-foo` is already settled for other ids, so bundle `foo` dedupes to
    `dw-foo-2`; bundle `foo-2`, resolved before any task exists, must not take
    that same key. Both are dispatched under distinct keys, both land DONE and
    both ids close.
    Ablation (performed): drop the `reserved` skip in
    `SweepEngine._bundle_name_for` -> FAILED (`foo-2` resolves to `dw-foo-2`
    too, `_admit` drops it as already held by a worker, and DW-2 stays open)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths,
        topology,
        [_bundle("foo", "DW-1"), _bundle("foo-2", "DW-2")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )
    engine.state.tasks["dw-foo"] = StoryTask(
        story_key="dw-foo", epic=0, phase=Phase.DONE, dw_ids=["DW-9"]
    )
    save_state(engine.run_dir, engine.state)

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert _dispatched(engine) == ["dw-foo-2", "dw-foo-2-2"]
    state = load_state(engine.run_dir)
    assert state.tasks["dw-foo-2"].dw_ids == ["DW-1"]
    assert state.tasks["dw-foo-2-2"].dw_ids == ["DW-2"]
    assert state.tasks["dw-foo-2"].phase == state.tasks["dw-foo-2-2"].phase == Phase.DONE
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open and not entries["DW-2"].open


def test_resumed_cycle_admits_a_dependent_whose_prerequisite_landed(project_v7_store_repo):
    """A coordinated sweep hard-stopped with bundle a's worker in flight and b
    (`after` a) still queued. The resume's settle pass lands a, so the resumed
    cycle re-materializes its cached plan without a (its id is closed,
    `entry-not-open`); b is still admitted, since a's DONE task is a met
    prerequisite, and lands.
    Ablation (performed): drop the `_bundle_landed_earlier` check in
    `SweepEngine._bundle_prerequisites` -> FAILED (b journals
    `sweep-bundle-prerequisite-unmet` naming a and is never spawned)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)
    holder: list[SweepEngine] = []

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge_hard_stop(holder[0])

    first = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2", after=(A,))],
        spawner=spawner,
        clock=TickClock(first_tick),
    )
    holder.append(first)
    first.run()
    before = load_state(first.run_dir)
    assert before.stopped and KB not in before.tasks  # premise: b never dispatched
    spawner.forced[spawner.request(KA).run_id] = "alive"  # a's worker outlived the stop

    def resumed_tick(n: int) -> None:
        if n == 2:
            spawner.complete_bundle(KA)
        for key in spawner.running():
            if key != KA and n >= 2:
                spawner.complete_bundle(key)

    resumed, _ = _resume(paths, first, spawner=spawner, clock=TickClock(resumed_tick))
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    skipped = [r for r in _records(resumed, "sweep-bundle-skipped") if r["name"] == A]
    assert skipped and skipped[-1]["reason"] == "entry-not-open"  # premise: a dropped
    assert _records(resumed, "sweep-bundle-prerequisite-unmet") == []
    assert [r.unit for r in spawner.requests] == [KA, KB]
    state = load_state(resumed.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open and not entries["DW-2"].open


def test_ledger_doubt_withholds_remaining_bundles(project_v7_store_repo):
    """A ledger doubt the run arms while a bundle's worker is in flight withholds
    the bundles still queued: bundle b, waiting `after` a, is withheld
    (`sweep-bundles-withheld`, one bundle, `ledger-unreadable`) and never
    spawned.
    Ablation (performed): drop the `_ledger_unfit_to_publish()` withhold at the
    head of `SweepEngine._admit` -> FAILED (b is spawned once a lands)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    holder: list[SweepEngine] = []

    def arm_doubt(req) -> None:
        if req.unit == KA:
            holder[0]._record_ledger_doubt()

    spawner = SweepBundleSpawner(paths, on_spawn=arm_doubt)

    def on_tick(n: int) -> None:
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2", after=(A,))],
        spawner=spawner,
        clock=TickClock(on_tick),
    )
    holder.append(engine)

    engine.run()

    assert [e for e in spawner.events if e[0] == "spawn"] == [("spawn", KA)]
    withheld = _records(engine, "sweep-bundles-withheld")
    assert [(r["bundles_not_run"], r["reason"]) for r in withheld] == [(1, "ledger-unreadable")]
    state = load_state(engine.run_dir)
    assert KB not in state.tasks
    assert ledger_entries(paths)["DW-2"].open


def test_nested_auto_sweep_fans_out_bundles_to_worker_runs(project_v7_store_repo):
    """A v7 sweep running nested inside another run's `run()` frame (an
    auto-sweep) coordinates like a top-level one at `max_parallel = 2`: its
    bundle is dispatched to a worker run, adopted and landed DONE on the target,
    no session but the triage is driven in-process, and no
    `coordinator-unavailable` row is journaled.
    Ablation (performed): restore an `_is_nested` -> "nested-sweep" arm in
    `_coordination_unavailable_reason` -> FAILED (the spawner is never called:
    the bundle is driven in-process and the mock adapter, scripted with the
    triage alone, has no dev session to give)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        if n == 2:
            spawner.complete_bundle(KA)

    engine = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(on_tick)
    )

    token = _run_depth.set(1)  # an outer engine's run() frame
    try:
        summary = engine.run()
    finally:
        _run_depth.reset(token)

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA]
    assert _dispatched(engine) == [KA]
    assert _records(engine, "coordinator-unavailable") == []
    starts = [r["role"] for r in _records(engine, "session-start")]
    assert starts == ["triage"]  # the bundle was built by its worker run
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == Phase.DONE
    assert _on_target(paths, engine, spawner.commits[KA])
    assert not ledger_entries(paths)["DW-1"].open


def test_nested_coordinator_honours_its_owners_hard_stop_request(project_v7_store_repo):
    """A nested coordinating sweep whose owner run got a hard `stop-request.json`
    (no signal: the file is the only channel) stops at its next tick: it fans
    out to its in-flight worker run (`worker-stop`, record `stopped`) and
    re-raises `RunStopped(via="stop-request")` for the owner to record. The
    owner's file is only read, never consumed: it is still on disk for the
    owner's own hard arm, and the nested sweep's own dir holds none.
    Ablation (performed): drop the owner check in `Engine._check_stop_request`
    -> FAILED (the coordinator keeps polling its worker until the tick clock's
    guard raises "deadlock")."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    spawner = SweepBundleSpawner(paths)
    owner_dir = runs.run_dir_for(paths.project, "20261210-000000-owner")
    owner_dir.mkdir(parents=True)
    owner_request = owner_dir / STOP_REQUEST_FILE

    def on_tick(n: int) -> None:
        if n == 2:
            owner_request.write_text(
                '{"requested_at": "2026-12-10T00:00:00", "mode": "hard"}', encoding="utf-8"
            )

    engine = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(on_tick)
    )

    depth = _run_depth.set(1)  # an outer engine's run() frame
    owner = runs.set_owner_run_dir(owner_dir)
    try:
        with pytest.raises(RunStopped) as raised:
            engine.run()
    finally:
        runs.reset_owner_run_dir(owner)
        _run_depth.reset(depth)

    assert raised.value.via == "stop-request" and not raised.value.graceful
    assert [d.name for d in spawner.stops] == [spawner.request(KA).run_id]
    assert [r["story_key"] for r in _records(engine, "worker-stop")] == [KA]
    assert load_state(engine.run_dir).workers[KA]["state"] == "stopped"
    assert owner_request.is_file()  # left for the owner's own hard arm
    assert not (engine.run_dir / STOP_REQUEST_FILE).exists()


def test_v6_sweep_never_coordinates(project):
    """A v6 sweep has no worker run to hand a bundle to: under worktree isolation
    at `max_parallel = 2` the spawner is never called, the bundle runs
    in-process by its own dev session, and exactly one `coordinator-unavailable`
    row names `v6-sweep`.
    Ablation (performed): drop the `store_topology` arm of
    `_coordination_unavailable_reason` -> FAILED (the sweep coordinates: the
    bundle is dispatched to the spawner and the coordinator waits on it until
    the tick clock's guard raises "deadlock")."""
    write_ledger(project, {"DW-1": "open"})
    spawner = SweepBundleSpawner(project)
    digest = Digest("")
    engine, adapter = make_sweep(
        project,
        [
            triage_effect(
                triage_result(["DW-1"], bundles=[{"name": A, "dw_ids": ["DW-1"], "intent": "x"}])
            ),
            wt_bundle_dev(project, A, ("DW-1",)),
        ],
        policy=_policy(2),
        worker_spawner=spawner,
        coordinator_sleep=TickClock(),
        digest_probe=digest,
        grants_probe=lambda: _GRANTS,
    )
    _trust(engine, digest)

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.requests == []
    assert _records(engine, "worker-dispatched") == []
    assert [r["reason"] for r in _records(engine, "coordinator-unavailable")] == ["v6-sweep"]
    assert len(adapter.sessions) == 2
    assert engine.state.tasks[KA].phase == Phase.DONE
    assert not ledger_entries(project)["DW-1"].open


# ------------------------------------------------- shared-store ledger publish

_CLOSE_SUBJECT = "chore(sweep): close resolved deferred-work entries"

_HARVEST = {
    "origin": f"spec-deferred plan-{KA}.md",
    "title": "The retry cap should be configurable",
    "reason": f"hardcoded while fixing {KA}",
    "location": "src/retry.py:88",
    "severity": "low",
    "source_spec": f"plan-{KA}.md",
}


def _ledger_rel(paths: ProjectPaths, store) -> str:
    return paths.deferred_work.resolve().relative_to(store.resolve()).as_posix()


def _ledger_store_commits(paths: ProjectPaths, store, since: str) -> list[tuple[str, str]]:
    """``(sha, subject)`` of every store commit after ``since`` touching the
    ledger, newest first."""
    out = git(store, "log", "--format=%H %s", f"{since}..HEAD", "--", _ledger_rel(paths, store))
    commits: list[tuple[str, str]] = []
    for line in out.splitlines():
        if line.strip():
            sha, subject = line.split(" ", 1)
            commits.append((sha, subject))
    return commits


def _harvested_rows(paths: ProjectPaths) -> list[str]:
    return [i for i, e in ledger_entries(paths).items() if e.title == _HARVEST["title"]]


def test_adopted_deferred_bundle_reopens_carries_and_publishes_in_lane(project_v7_store_repo):
    """A shared-store worker that closed its bundle's id early and harvested one
    finding, then deferred, is settled by its coordinator in the integration
    lane: the early close is reopened (`sweep-bundle-reopened` naming the id),
    the harvest is carried into the shared ledger exactly once, and the ledger
    writes reach the store repository in exactly one store commit for the run,
    the ledger left clean there.
    Ablation (performed): make `SweepEngine._settle_deferred_head` return at
    once -> FAILED (no `sweep-bundle-reopened` row: the worker's early close of
    DW-1 stands)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    store = project_v7_store_repo.output_folder
    setup = git(store, "rev-parse", "HEAD")
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        if n == 2 and KA in spawner.running():
            spawner.complete_bundle(KA, Phase.DEFERRED, close_ledger=True, harvest=_HARVEST)
            assert not ledger_entries(paths)["DW-1"].open  # premise: the early close

    engine = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(on_tick)
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.events == [("spawn", KA), ("complete", KA)]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == Phase.DEFERRED
    reopened = _records(engine, "sweep-bundle-reopened")
    assert [(r["story_key"], r["dw_ids"]) for r in reopened] == [(KA, ["DW-1"])]
    assert ledger_entries(paths)["DW-1"].open
    assert len(_harvested_rows(paths)) == 1
    commits = _ledger_store_commits(paths, store, setup)
    assert [subject for _sha, subject in commits] == [_CLOSE_SUBJECT]
    assert git(store, "status", "--porcelain", "--", _ledger_rel(paths, store)) == ""
    assert not state.sweep_ledger_store_publish_owed


@pytest.mark.parametrize("crash_at", ["publish", "retire"])
def test_deferred_head_settle_is_idempotent_across_a_crash(project_v7_store_repo, crash_at):
    """A coordinator that dies inside a DEFERRED lane head's settle leaves the
    head queued, and the resumed coordinator settles it again: either the
    process dies after the reopen and the harvest carry but before the ledger
    publish (``publish``), or after the whole settle, its barrier latch saved,
    but before the lane retires the head (``retire``). The re-run reopens
    nothing a second time (one `sweep-bundle-reopened` row), its carry appends
    nothing (the harvest is in the ledger once, the replay's `harvest-carried`
    row names no id), and the ledger reaches the store in exactly one commit,
    the cycle barrier's, the latch cleared and the head retired.
    Ablation (performed): drop the `_ledger_publish_at_barrier` arm of
    `SweepEngine._publish_deferred_ledger` -> FAILED (both cases: the re-run
    commits the ledger under "record a deferred bundle's ledger writes" from the
    lane, not the barrier's one commit; ``retire`` also fails its premise that
    the crash left the latch persisted)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    store = project_v7_store_repo.output_folder
    setup = git(store, "rev-parse", "HEAD")
    spawner = SweepBundleSpawner(paths)

    def on_tick(n: int) -> None:
        if n == 2 and KA in spawner.running():
            spawner.complete_bundle(KA, Phase.DEFERRED, close_ledger=True, harvest=_HARVEST)

    engine = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(on_tick)
    )
    calls: list[str] = []
    if crash_at == "publish":
        real_publish = engine._publish_deferred_ledger

        def crash_once(task: StoryTask) -> None:
            calls.append(task.story_key)
            if len(calls) == 1:
                raise RuntimeError("host lost mid-settle")
            real_publish(task)

        engine._publish_deferred_ledger = crash_once  # type: ignore[method-assign]
    else:
        real_settle = engine._settle_deferred_head

        def crash_after(task: StoryTask) -> None:
            real_settle(task)
            calls.append(task.story_key)
            raise RuntimeError("host lost mid-settle")

        engine._settle_deferred_head = crash_after  # type: ignore[method-assign]

    crashed = engine.run()

    assert crashed.crashed and "host lost mid-settle" in (crashed.crash_error or "")
    assert calls == [KA]
    mid = load_state(engine.run_dir)
    assert mid.integration_queue == [KA]  # premise: the head is still queued
    assert mid.sweep_ledger_store_publish_owed is (crash_at == "retire")
    assert ledger_entries(paths)["DW-1"].open and len(_harvested_rows(paths)) == 1
    assert _ledger_store_commits(paths, store, setup) == []

    resumed, adapter = _resume(paths, engine, spawner=spawner, clock=TickClock())
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert adapter.sessions == []
    reopened = _records(resumed, "sweep-bundle-reopened")
    assert [(r["story_key"], r["dw_ids"]) for r in reopened] == [(KA, ["DW-1"])]
    carried = [r["dw_ids"] for r in _records(resumed, "harvest-carried")]
    assert len(carried) == 2 and len(carried[0]) == 1 and carried[1] == []
    assert ledger_entries(paths)["DW-1"].open
    assert len(_harvested_rows(paths)) == 1
    commits = _ledger_store_commits(paths, store, setup)
    assert [subject for _sha, subject in commits] == [_CLOSE_SUBJECT]
    assert git(store, "status", "--porcelain", "--", _ledger_rel(paths, store)) == ""
    final = load_state(resumed.run_dir)
    assert not final.sweep_ledger_store_publish_owed
    assert KA not in final.integration_queue
    assert final.tasks[KA].phase == Phase.DEFERRED


def test_t3_ledger_store_commit_waits_for_cycle_barrier(project_v7_store_repo):
    """Two bundles over the T3 store: a's worker builds while b's worker, still
    in flight, has already closed b's id in the one shared ledger. a lands, yet
    no ledger store commit is made while b is in flight (a whole-file commit
    then would publish b's close before b's code landed); once b lands too the
    cycle's zero-in-flight barrier makes exactly one ledger store commit,
    "chore(sweep): close resolved deferred-work entries", holding both ids
    closed, and the persisted latch is clear.
    Ablation (performed): drop the `_ledger_publish_at_barrier` arm of
    `SweepEngine._publish_bundle_close` (publish at landing again) -> FAILED (a's
    landing commits the ledger while b is in flight, with b's early close in
    it)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    store = project_v7_store_repo.output_folder
    setup = git(store, "rev-parse", "HEAD")
    spawner = SweepBundleSpawner(paths)
    holder: list[SweepEngine] = []
    mid_flight: list[tuple[int, list[tuple[str, str]], bool]] = []

    def on_tick(n: int) -> None:
        if n == 1:
            spawner.close_early(KB)
            spawner.complete_bundle(KA)
        if KB in spawner.running():
            merged = [r["story_key"] for r in _records(holder[0], "unit-merged")]
            mid_flight.append((n, _ledger_store_commits(paths, store, setup), KA in merged))
        if n == 5:
            spawner.complete_bundle(KB)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(on_tick),
    )
    holder.append(engine)

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert any(a_landed for _n, _c, a_landed in mid_flight)  # premise: a landed mid-flight
    assert [c for _n, c, _a in mid_flight if c] == []  # no ledger commit while b flew
    assert [r["story_key"] for r in _records(engine, "unit-merged")] == [KA, KB]
    commits = _ledger_store_commits(paths, store, setup)
    assert [subject for _sha, subject in commits] == [_CLOSE_SUBJECT]
    head_ledger = git(store, "show", f"{commits[0][0]}:{_ledger_rel(paths, store)}")
    assert deferredwork.open_ids(head_ledger) == set()
    assert git(store, "status", "--porcelain", "--", _ledger_rel(paths, store)) == ""
    committed = [r["story_key"] for r in _records(engine, "store-committed")]
    assert committed.count("sweep-cycle-1") == 1
    state = load_state(engine.run_dir)
    assert not state.sweep_ledger_store_publish_owed
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE


def test_owed_ledger_publish_replays_on_resume(project_v7_store_repo):
    """A coordinated sweep that died at its cycle barrier persisted the owed
    ledger store commit (`sweep_ledger_store_publish_owed`) with the ledger
    dirty in the store. The resume publishes it, one "chore(sweep): close
    resolved deferred-work entries" commit holding the dirty close, before the
    resumed cycle's triage session starts, and clears the latch.
    Ablation (performed): drop the `_publish_owed_ledger()` call at the end of
    `SweepEngine._settle_parallel_units` -> FAILED (the owed commit is made only
    after cycle 1's triage session started)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    store = project_v7_store_repo.output_folder
    setup = git(store, "rev-parse", "HEAD")
    digest = Digest("")
    engine, _ = make_sweep(
        paths,
        [],
        policy=_policy(2),
        store_topology=topology.to_dict(),
        worker_spawner=SweepBundleSpawner(paths),
        coordinator_sleep=TickClock(),
        digest_probe=digest,
        grants_probe=lambda: _GRANTS,
    )
    _trust(engine, digest)
    # the barrier's whole-file commit was owed when the host died: a bundle's
    # close sits uncommitted in the store's ledger
    deferredwork.mark_done_many_reopenable(
        paths.deferred_work,
        ["DW-2"],
        "2026-12-08",
        runs.bundle_close_note(KB),
        runs.bundle_close_operation_id(engine.state.run_id, KB),
    )
    engine.state.sweep_ledger_store_publish_owed = True
    save_state(engine.run_dir, engine.state)
    assert git(store, "status", "--porcelain", "--", _ledger_rel(paths, store)) != ""  # premise

    triage = triage_effect(triage_result(["DW-1"], skip=[{"id": "DW-1", "reason": "later"}]))
    resumed, adapter = _resume(
        paths, engine, spawner=SweepBundleSpawner(paths), clock=TickClock(), script=(triage,)
    )
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    commits = _ledger_store_commits(paths, store, setup)
    assert [subject for _sha, subject in commits] == [_CLOSE_SUBJECT]
    head_ledger = git(store, "show", f"{commits[0][0]}:{_ledger_rel(paths, store)}")
    assert deferredwork.open_ids(head_ledger) == {"DW-1"}
    assert git(store, "status", "--porcelain", "--", _ledger_rel(paths, store)) == ""
    entries = resumed.journal.entries()
    published = next(
        i
        for i, e in enumerate(entries)
        if e["kind"] == "store-committed" and e.get("commit") == commits[0][0]
    )
    triage_start = next(
        i
        for i, e in enumerate(entries)
        if e["kind"] == "session-start" and e.get("role") == "triage"
    )
    assert published < triage_start
    assert len(adapter.sessions) == 1
    assert not load_state(resumed.run_dir).sweep_ledger_store_publish_owed


def _lodge_hard_stop(engine: SweepEngine) -> None:
    """Drop a stop request the way `bmad-loop stop` (hard) would."""
    (engine.run_dir / STOP_REQUEST_FILE).write_text(
        '{"requested_at": "2026-12-08T00:00:00", "mode": "hard"}', encoding="utf-8"
    )


def test_resume_readopts_and_settles_before_retriage(project_v7_store_repo):
    """A coordinated sweep hard-stopped with bundle a's worker in flight is
    resumed while that worker still runs. The resume's settle pass re-adopts
    the worker (`worker-readopted`, never re-spawned), waits for it and lands
    its bundle (`unit-merged`) before anything else reads the run's bundle
    tasks: no `sweep-inflight-redrive` or `sweep-inflight-stranded` row names
    it, no session is driven for it in-process, and the resumed run never
    starts a triage session ahead of the landing.
    Ablation (performed): drop the `_settle_parallel_units()` call in
    `SweepEngine._loop` -> FAILED (the resumed cycle's stranded-bundle check
    journals `sweep-inflight-stranded` for a's placeholder before the
    coordinator re-adopts and lands it)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    spawner = SweepBundleSpawner(paths)
    holder: list[SweepEngine] = []

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge_hard_stop(holder[0])

    first = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(first_tick)
    )
    holder.append(first)
    stopped = first.run()
    assert stopped.paused or load_state(first.run_dir).stopped  # premise: a hard stop
    before = load_state(first.run_dir)
    assert before.workers[KA]["state"] == "stopped"  # premise: the worker was in flight
    old = spawner.request(KA)
    spawner.forced[old.run_id] = "alive"  # its process outlived the stop

    def resumed_tick(n: int) -> None:
        if n == 2:
            spawner.complete_bundle(KA)

    offset = len(first.journal.entries())
    resumed, adapter = _resume(paths, first, spawner=spawner, clock=TickClock(resumed_tick))
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    entries = resumed.journal.entries()[offset:]  # the resumed process's rows
    kinds = [e["kind"] for e in entries]
    assert [r.unit for r in spawner.requests] == [KA]  # spawned once, never re-spawned
    assert [e["story_key"] for e in entries if e["kind"] == "worker-readopted"] == [KA]
    assert [e["story_key"] for e in entries if e["kind"] == "unit-merged"] == [KA]
    landed = kinds.index("unit-merged")
    assert "sweep-inflight-stranded" not in kinds
    assert "sweep-inflight-redrive" not in kinds
    triage_starts = [
        i
        for i, e in enumerate(entries)
        if e["kind"] == "session-start" and e.get("role") == "triage"
    ]
    assert all(i > landed for i in triage_starts)
    assert adapter.sessions == []  # the bundle is never driven in-process
    final = load_state(resumed.run_dir)
    assert final.tasks[KA].phase == Phase.DONE
    assert _on_target(paths, resumed, spawner.commits[KA])
    assert not ledger_entries(paths)["DW-1"].open


def test_finish_inflight_bundles_leaves_a_worker_owned_placeholder(project_v7_store_repo):
    """The sweep's in-flight recovery pass leaves a bundle whose worker run still
    holds it (record ``running``) to the coordinator: on a resumed coordinator's
    persisted placeholder it recovers nothing (returns 0), journals no
    `sweep-inflight-redrive` and starts no session.
    Ablation (performed): drop the `_inflight_owned_elsewhere` skip in
    `SweepEngine._finish_inflight_bundles` -> FAILED (the placeholder is
    re-driven in-process: a dev session for it starts on the parent's adapter,
    whose empty script raises `ScriptExhausted`)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    spawner = SweepBundleSpawner(paths)
    holder: list[SweepEngine] = []

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge_hard_stop(holder[0])

    first = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(first_tick)
    )
    holder.append(first)
    first.run()
    state = load_state(first.run_dir)
    assert not state.tasks[KA].settled  # premise: a placeholder, not terminal
    state.workers[KA]["state"] = "running"
    offset = len(first.journal.entries())
    engine, adapter = _resume(paths, first, spawner=spawner, clock=TickClock(), state=state)

    recovered = engine._finish_inflight_bundles()

    assert recovered == 0
    kinds = [e["kind"] for e in engine.journal.entries()[offset:]]
    assert "sweep-inflight-redrive" not in kinds
    assert adapter.sessions == []
    assert engine.state.tasks[KA].phase == state.tasks[KA].phase


def _hard_stopped_dispatch(v7) -> tuple[ProjectPaths, SweepBundleSpawner, SweepEngine]:
    """A coordinating sweep over one bundle (A, DW-1) hard-stopped at tick 2,
    its worker dispatched and KA left an unsettled placeholder."""
    paths, topology = _store_ledger(v7, ("DW-1",))
    spawner = SweepBundleSpawner(paths)
    holder: list[SweepEngine] = []

    def first_tick(n: int) -> None:
        if n == 2:
            _lodge_hard_stop(holder[0])

    first = _coordinator(
        paths, topology, [_bundle(A, "DW-1")], spawner=spawner, clock=TickClock(first_tick)
    )
    holder.append(first)
    first.run()
    assert not load_state(first.run_dir).tasks[KA].settled  # premise: a placeholder
    return paths, spawner, first


def _orphaned_placeholder_state(first: SweepEngine) -> RunState:
    """KA's persisted placeholder as a dispatch that crashed before saving its
    worker record leaves it: no record, not queued, no dispatch stamp."""
    state = load_state(first.run_dir)
    del state.workers[KA]
    state.integration_queue = [k for k in state.integration_queue if k != KA]
    state.tasks[KA].dispatch_seq = None
    state.tasks[KA].dispatch_base = ""
    return state


def _assert_settled_in_resume_pass(
    paths: ProjectPaths,
    spawner: SweepBundleSpawner,
    resumed: SweepEngine,
    adapter: MockAdapter,
    offset: int,
    *,
    rearmed: bool,
) -> None:
    redrives = [
        e for e in resumed.journal.entries()[offset:] if e["kind"] == "sweep-inflight-redrive"
    ]
    assert [(e["story_key"], e["rearmed"]) for e in redrives] == [(KA, rearmed)]
    assert [r.unit for r in spawner.requests] == [KA]  # the first run's spawn only
    final = load_state(resumed.run_dir)
    task = final.tasks[KA]
    assert task.phase is Phase.DONE
    assert not task.rearmed
    assert task.commit_sha and _on_target(paths, resumed, task.commit_sha)
    assert not ledger_entries(paths)["DW-1"].open
    assert [s.role for s in adapter.sessions] == ["dev"]


def test_coordinated_resume_settles_a_rearmed_bundle_in_its_resume_pass(project_v7_store_repo):
    """DW-697 shape (a): a bundle `resolve` re-armed (PENDING, ``rearmed``, the
    next generation) whose worker record already reads ``integrated`` is driven
    to DONE by the resumed coordinator's resume pass, in-process on the parent's
    adapter with the re-arm latch read and then cleared, and no second worker
    run is spawned for it.
    Ablation (performed): replace `_loop`'s `self._finish_inflight_bundles()`
    call with ``0`` -> FAILED (no `sweep-inflight-redrive` row: admission drops
    the key its ``integrated`` record names, and the bundle is left stranded
    PENDING, `sweep-inflight-stranded`, with DW-1 open)."""
    paths, spawner, first = _hard_stopped_dispatch(project_v7_store_repo)
    state = load_state(first.run_dir)
    state.workers[KA]["state"] = "integrated"
    state.integration_queue = [k for k in state.integration_queue if k != KA]
    state.tasks[KA].rearmed = True
    state.tasks[KA].generation += 1
    offset = len(first.journal.entries())
    resumed, adapter = _resume(
        paths,
        first,
        spawner=spawner,
        clock=TickClock(),
        state=state,
        script=(_bw_dev_effect(paths, A),),
    )

    summary = resumed.run()

    assert not summary.paused and not summary.crashed
    _assert_settled_in_resume_pass(paths, spawner, resumed, adapter, offset, rearmed=True)


def test_coordinated_resume_settles_an_orphaned_placeholder_in_its_resume_pass(
    project_v7_store_repo,
):
    """DW-697 shape (b): a dispatch that crashed before its worker record was
    saved leaves a persisted placeholder no record holds. The resumed
    coordinator's resume pass settles it in-process before any admission, and
    no new worker run is spawned for it.
    Ablation (performed): replace `_loop`'s `self._finish_inflight_bundles()`
    call with ``0`` -> FAILED (admission meets the unsettled task and the
    for_worker guard in `_prepare_bundle_task` crashes the run).
    Ablation (performed): remove the ``elif for_worker`` raise AND replace
    `_loop`'s `self._finish_inflight_bundles()` call with ``0`` -> FAILED
    (admission recovers KA and re-dispatches it: `spawner.requests` reads
    ``[KA, KA]`` and the run crashes with ``deadlock``)."""
    paths, spawner, first = _hard_stopped_dispatch(project_v7_store_repo)
    state = _orphaned_placeholder_state(first)
    offset = len(first.journal.entries())
    resumed, adapter = _resume(
        paths,
        first,
        spawner=spawner,
        clock=TickClock(),
        state=state,
        script=(_bw_dev_effect(paths, A),),
    )

    summary = resumed.run()

    assert not summary.paused and not summary.crashed
    _assert_settled_in_resume_pass(paths, spawner, resumed, adapter, offset, rearmed=False)


def test_coordinated_admission_refuses_an_unsettled_bundle_task(project_v7_store_repo):
    """DW-697 shape (c): coordinated admission (`_prepare_bundle_task` with
    ``for_worker``) that meets an unsettled persisted bundle task no worker
    holds raises naming the key and the resume pass, without running
    `_recover_inflight_bundle`: no `resume-restart` row, the phase unchanged.
    Ablation (performed): remove the ``elif for_worker`` raise in
    `SweepEngine._prepare_bundle_task` -> FAILED (DID NOT RAISE: recovery journals
    `resume-restart` and the call returns the task for dispatch)."""
    paths, spawner, first = _hard_stopped_dispatch(project_v7_store_repo)
    state = _orphaned_placeholder_state(first)
    phase = state.tasks[KA].phase
    offset = len(first.journal.entries())
    engine, adapter = _resume(paths, first, spawner=spawner, clock=TickClock(), state=state)

    with pytest.raises(RuntimeError, match=rf"{KA}.*_finish_inflight_bundles"):
        engine._prepare_bundle_task(Bundle(A, ("DW-1",), "fix"), 1, landed=None, for_worker=True)

    kinds = [e["kind"] for e in engine.journal.entries()[offset:]]
    assert "resume-restart" not in kinds
    assert engine.state.tasks[KA].phase == phase
    assert adapter.sessions == []


# ------------------------------------------------------------------ re-cut

_RECUT = ParallelPolicy(recut_attempts=1)


def _attempts(spawner: FakeWorkerSpawner, key: str) -> int:
    return sum(1 for r in spawner.requests if r.unit == key)


def _recomplete_bundle(spawner: SweepBundleSpawner, key: str, text: str, **kw) -> bool:
    """Play out ``key``'s re-cut worker run (its second dispatch) once it runs,
    writing ``text`` as the shared line. Whether it was played."""
    if _attempts(spawner, key) == 2 and key in spawner.running():
        spawner.complete_bundle(key, before_commit=_write_shared_line(text), **kw)
        return True
    return False


def _recut_first_conflict(spawner: SweepBundleSpawner, **kw) -> Callable[[int], None]:
    """A tick that builds a and b on the same line at tick 3 (both adopted in
    one poll, so the lane lands a and b's candidate conflicts), then plays b's
    re-cut worker out on the new target. ``kw`` goes to every completion."""

    def on_tick(n: int) -> None:
        if n == 3:
            spawner.complete_bundle(
                KA, before_commit=_write_shared_line("from a"), **kw.get(KA, {})
            )
            spawner.complete_bundle(
                KB, before_commit=_write_shared_line("from b"), **kw.get(KB, {})
            )
        _recomplete_bundle(spawner, KB, "from b, re-cut", **kw.get(KB, {}))

    return on_tick


def test_conflicting_bundle_is_recut_and_lands(project_v7_store_repo):
    """`[parallel] recut_attempts = 1`, shared store: bundles a and b write the
    same line. a lands; b's pre-check candidate conflicts, so instead of
    escalating it is re-cut (`unit-recut`, scope ``sweep`` latched), its early
    shared-ledger close reopened (`sweep-bundle-reopened`, DW-2 open again),
    and it is re-dispatched from the target a landed on. The re-built bundle
    lands, both entries end closed once, and the run never pauses.
    Ablation (performed): `_recut_requested` returning False -> FAILED (b
    escalates and the run pauses, as the characterization pins)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)
    reopened_at: list[bool] = []
    base_tick = _recut_first_conflict(spawner)

    def on_tick(n: int) -> None:
        if _attempts(spawner, KB) == 2 and not reopened_at:
            reopened_at.append(ledger_entries(paths)["DW-2"].open)
        base_tick(n)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=_RECUT,
    )
    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB, KB]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE
    assert _records(engine, "story-escalated") == []
    assert _records(engine, "run-paused") == []
    assert _records(engine, "drain-started") == []
    [recut] = _records(engine, "unit-recut")
    assert (recut["story_key"], recut["trigger"], recut["attempt"]) == (KB, "conflict", 1)
    first_b = verify.rev_parse_revision(paths.repo_root, recut["preserve_ref"])
    [latched] = _records(engine, "overlap-latched")
    assert latched["scope"] == "sweep" and state.overlap_latched == ["sweep"]
    assert state.recut_pending == [] and state.tasks[KB].recut_count == 1
    # the early close was reopened before the re-dispatch, and closed again by it
    assert [r["story_key"] for r in _records(engine, "sweep-bundle-reopened")] == [KB]
    assert [r["dw_ids"] for r in _records(engine, "sweep-bundle-reopened")] == [["DW-2"]]
    assert reopened_at == [True]
    first_req, second_req = [r for r in spawner.requests if r.unit == KB]
    assert recut["worker_run"] == first_req.run_id
    assert verify.is_ancestor(paths.repo_root, spawner.commits[KA], second_req.base)
    assert not verify.is_ancestor(paths.repo_root, spawner.commits[KA], first_req.base)
    redispatched = [r for r in _records(engine, "worker-dispatched") if r["story_key"] == KB]
    assert [r.get("recut") for r in redispatched] == [None, 1]
    assert _on_target(paths, engine, spawner.commits[KA])
    assert _on_target(paths, engine, spawner.commits[KB])
    assert not _on_target(paths, engine, first_b)
    entries = ledger_entries(paths)
    assert sorted(entries) == ["DW-1", "DW-2"]
    assert not entries["DW-1"].open and not entries["DW-2"].open


def test_recut_reopen_fault_pauses_with_the_built_bundle_kept(project_v7_store_repo, monkeypatch):
    """A re-cut whose shared-ledger reopen faults does not degrade: b's reopen
    (`_reopen_ledger_after_defer`) raises, `sweep-bundle-reopen-failed` is
    journaled, and the run pauses at ``story-gate`` on b before anything is
    replaced. b stays BUILT in the integration lane with its close on record
    (``bundle_closes_intended``), nothing is re-cut pending and DW-2 still
    reads ``done``. The resume retries the re-cut over the same preserve ref:
    the reopen now succeeds, b is re-dispatched once and lands.
    Ablation (performed): the re-cut's reopen called with ``may_degrade`` True
    -> FAILED (the fault is only journaled and b is re-cut with its close
    dropped)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)
    first = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(_recut_first_conflict(spawner)),
        parallel=_RECUT,
    )

    def fault(task: StoryTask) -> None:
        raise OSError(f"simulated ledger fault for {task.story_key}")

    # a scoped context, not `monkeypatch.undo()`: undo would also revert the
    # autouse fixtures' patches (the state-root isolation the grant write uses)
    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(first, "_reopen_ledger_after_defer", fault)
        summary = first.run()

    assert summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB]
    [failed] = _records(first, "sweep-bundle-reopen-failed")
    assert (failed["story_key"], failed["dw_ids"]) == (KB, ["DW-2"])
    assert _records(first, "unit-recut") == []
    state = load_state(first.run_dir)
    assert (state.paused_stage, state.paused_story_key) == ("story-gate", KB)
    assert "simulated ledger fault" in (state.paused_reason or "")
    assert state.tasks[KA].phase == Phase.DONE
    assert state.tasks[KB].phase == Phase.BUILT and KB in state.integration_queue
    assert state.tasks[KB].bundle_closes_intended == ["DW-2"]
    assert state.tasks[KB].recut_count in (None, 0)
    assert state.recut_pending == [] and state.overlap_latched == []
    assert state.workers[KB]["state"] == "built"
    assert not ledger_entries(paths)["DW-2"].open
    # `bmad-loop resume` stamps the grant set afresh, as the CLI does
    runs.write_trusted_grants_digest(paths.project, first.state.run_id, _GRANTS)

    def resumed_tick(n: int) -> None:
        del n
        _recomplete_bundle(spawner, KB, "from b, re-cut")

    resumed, _ = _resume(paths, first, spawner=spawner, clock=TickClock(resumed_tick))
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB, KB]
    [recut] = _records(resumed, "unit-recut")
    assert recut["story_key"] == KB
    final = load_state(resumed.run_dir)
    assert final.tasks[KB].phase == Phase.DONE and final.recut_pending == []
    assert _on_target(paths, resumed, spawner.commits[KB])
    assert not ledger_entries(paths)["DW-2"].open


def test_t1_conflicting_bundle_is_recut_and_lane_carries_once(project_v7):
    """Under T1 a conflicting bundle's close and harvest live only in its worker's
    worktree copy, left out of its unit commit (DW-692), so the re-cut has
    nothing to undo: no `sweep-bundle-reopened`. Once the re-cut bundle lands
    the lane carries its close and its harvested finding onto the target
    exactly once: one close commit per bundle, each finding filed once, and the
    main ledger clean."""
    paths = _v7_paths(project_v7)
    write_ledger(paths, {"DW-1": "open", "DW-2": "open"})
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T1"
    spawner = SweepBundleSpawner(paths, ledger_in_checkout=True)
    harvests = {
        KA: _t1_harvest(KA, "The retry cap should be configurable"),
        KB: _t1_harvest(KB, "The backoff base should be configurable"),
    }
    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
        spawner=spawner,
        clock=TickClock(
            _recut_first_conflict(
                spawner, **{KA: {"harvest": harvests[KA]}, KB: {"harvest": harvests[KB]}}
            )
        ),
        parallel=_RECUT,
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB, KB]
    assert [r["story_key"] for r in _records(engine, "unit-recut")] == [KB]
    assert _records(engine, "sweep-bundle-reopened") == []
    assert [r["story_key"] for r in _records(engine, "unit-merged")] == [KA, KB]
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open and not entries["DW-2"].open
    filed = {
        title: [i for i, e in entries.items() if e.title == title]
        for title in (h["title"] for h in harvests.values())
    }
    assert all(len(ids) == 1 for ids in filed.values()), filed
    repo = paths.repo_root
    subjects = git(repo, "log", "--format=%s").splitlines()
    for key in (KA, KB):
        assert subjects.count(f"chore(deferred-work): close {key}'s bundle ids") == 1
    ledger_rel = paths.deferred_work.relative_to(repo).as_posix()
    assert git(repo, "status", "--porcelain", "--", ledger_rel) == ""


def test_sweep_latches_after_recut(project_v7_store_repo):
    """After b's re-cut latches the sweep to serial, a third bundle c waits while
    b's re-dispatched worker runs (`admission-held` ``overlap-serialized``) and
    is dispatched only once b landed, though a slot was free.
    Ablation (performed): drop the `overlap_hold` check in `SweepEngine._admit`
    -> FAILED (c spawns while b's re-cut worker runs, with no hold row)."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2", "DW-3"))
    spawner = SweepBundleSpawner(paths)
    base_tick = _recut_first_conflict(spawner)

    def on_tick(n: int) -> None:
        base_tick(n)
        if KC in spawner.running():
            spawner.complete_bundle(KC)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2"), _bundle(C, "DW-3")],
        spawner=spawner,
        clock=TickClock(on_tick),
        parallel=_RECUT,
    )

    summary = engine.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB, KB, KC]
    holds = [r for r in _records(engine, "admission-held") if r["reason"] == "overlap-serialized"]
    assert [r["story_key"] for r in holds] == [KC]
    # c is dispatched only after b's re-cut attempt completed
    completes = [i for i, e in enumerate(spawner.events) if e == ("complete", KB)]
    assert len(completes) == 2
    assert spawner.events.index(("spawn", KC)) > completes[1]
    state = load_state(engine.run_dir)
    assert all(state.tasks[k].phase == Phase.DONE for k in (KA, KB, KC))
    assert [r["story_key"] for r in _records(engine, "unit-merged")] == [KA, KB, KC]


def test_recut_bundle_is_not_graded_or_driven_in_process(project_v7_store_repo, monkeypatch):
    """A coordinator crashes right after `_recut_unit` saved b re-cut pending (its
    record ``recut``, pid 0). On the resumed coordinator the in-flight recovery
    pass leaves b alone (`_inflight_owned_elsewhere`: no
    `sweep-inflight-redrive`, no session), and an admission round over a queue
    rebuilt with b drops it without grading it or dispatching it. The resume
    then re-dispatches b exactly once, from its persisted placeholder, and it
    lands.
    Ablation (performed): drop the ``recut_pending`` arm of `SweepEngine._admit`
    -> FAILED (b is graded as if settled). Ablation (performed): drop
    ``"recut"``'s ownership in `_inflight_owned_elsewhere` (read it as
    built) -> FAILED (b is re-driven in-process)."""
    from bmad_loop import coordinator_flow as coordinator_flow_mod

    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1", "DW-2"))
    spawner = SweepBundleSpawner(paths)

    def first_tick(n: int) -> None:
        if n == 3:
            spawner.complete_bundle(KA, before_commit=_write_shared_line("from a"))
            spawner.complete_bundle(KB, before_commit=_write_shared_line("from b"))

    def crash(*_a, **_k) -> None:
        raise RuntimeError("simulated crash after the re-cut save")

    # a scoped context, not `monkeypatch.undo()`: undo would also revert the
    # autouse fixtures' patches (the fake pid probe, the state-root isolation)
    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(coordinator_flow_mod, "discard_candidate_worktree", crash)
        first = _coordinator(
            paths,
            topology,
            [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
            spawner=spawner,
            clock=TickClock(first_tick),
            parallel=_RECUT,
        )
        summary = first.run()
    assert summary.crashed, "the simulated crash must surface"
    # `bmad-loop resume` stamps the grant set afresh (the crash's end cleared it)
    runs.write_trusted_grants_digest(paths.project, first.state.run_id, _GRANTS)
    crashed = load_state(first.run_dir)
    assert crashed.recut_pending == [KB]
    assert crashed.workers[KB]["state"] == "recut" and crashed.workers[KB]["pid"] == 0
    assert _attempts(spawner, KB) == 1
    offset = len(first.journal.entries())

    probe, probe_adapter = _resume(paths, first, spawner=spawner, clock=TickClock())
    assert probe._finish_inflight_bundles() == 0
    probe._bundle_cycle = 1
    probe._bundle_names = {B: (B, 1)}
    probe._bundle_queue.append(Bundle(name=B, dw_ids=("DW-2",), intent="fix fix-b"))
    probe._admit()
    assert not probe._bundle_queue
    assert probe._bundle_graded == []
    assert _attempts(spawner, KB) == 1  # dropped, never dispatched by admission
    kinds = [e["kind"] for e in probe.journal.entries()[offset:]]
    assert "sweep-inflight-redrive" not in kinds
    assert probe_adapter.sessions == []

    def resumed_tick(n: int) -> None:
        del n
        _recomplete_bundle(spawner, KB, "from b, re-cut")

    resumed, adapter = _resume(paths, first, spawner=spawner, clock=TickClock(resumed_tick))
    summary = resumed.run()

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert [r.unit for r in spawner.requests] == [KA, KB, KB]
    assert len(_records(resumed, "unit-recut")) == 1
    redispatched = [r for r in _records(resumed, "worker-dispatched") if r["story_key"] == KB]
    assert [r.get("recut") for r in redispatched] == [None, 1]
    kinds = [e["kind"] for e in resumed.journal.entries()[offset:]]
    assert "sweep-inflight-redrive" not in kinds
    assert adapter.sessions == []
    final = load_state(resumed.run_dir)
    assert final.recut_pending == [] and final.tasks[KB].phase == Phase.DONE
    assert _on_target(paths, resumed, spawner.commits[KB])
    assert not ledger_entries(paths)["DW-2"].open
