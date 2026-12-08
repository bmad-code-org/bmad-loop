"""The v7 sweep's parallel bundle fan-out (`SweepEngine._coordinate_bundles`)
driven end to end through `engine.run()`: the admission cap, dispatch-ordered
landing, the T1 one-at-a-time hold, ``after`` gating on the prerequisite's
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
"""

from __future__ import annotations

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

from bmad_loop import artifact_publication, deferredwork, runs, ticketstore, verify, workerrun
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.coordinator import HOLD_LEDGER_IN_CHECKOUT, HOLD_PREREQUISITE_PENDING
from bmad_loop.engine import _run_depth
from bmad_loop.journal import load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.policy import DevPolicy, GatesPolicy, Policy, ReviewPolicy, ScmPolicy
from bmad_loop.sweep import SweepEngine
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
    worktree's own ledger copy and rides the unit commit instead."""

    def __init__(self, paths: ProjectPaths, *, ledger_in_checkout: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.paths = paths
        self.ledger_in_checkout = ledger_in_checkout

    def complete_bundle(self, key: str, phase: Phase = Phase.BUILT) -> str | None:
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
            git(worktree, "add", "-A")
            git(worktree, "commit", "-q", "-m", f"build {key}")
            sha = git(worktree, "rev-parse", "HEAD")
            task.bundle_closes_intended = list(dw_ids)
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


def _policy(max_parallel: int = 2) -> Policy:
    return Policy(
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
) -> SweepEngine:
    """A v7 sweep whose triage returns ``bundles`` over their ids, fanning out
    through ``spawner`` with ``clock`` as its tick sleep, its config and grant
    digests matching the run's trusted ones."""
    ids = [i for b in bundles for i in b["dw_ids"]]
    digest = Digest("")
    engine, _ = make_sweep(
        paths,
        [triage_effect(triage_result(ids, bundles=bundles)), *script],
        policy=_policy(max_parallel),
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


def test_t1_ledger_admits_one_bundle_at_a_time(project_v7):
    """Under layout T1 the code repository tracks the ledger, so each bundle's
    close rides its own landing: two independent bundles at `max_parallel = 2`
    are admitted one at a time (`admission-held`, `ledger-in-checkout`), the
    second spawned only after the first landed. Both land DONE with their ids
    closed in the main checkout's ledger.
    Ablation (performed): drop the `_ledger_in_checkout() and _pending_work()`
    hold in `SweepEngine._admit` -> FAILED (the second worker spawns before the
    first completes)."""
    paths = _v7_paths(project_v7)
    write_ledger(paths, {"DW-1": "open", "DW-2": "open"})
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == "T1"
    spawner = SweepBundleSpawner(paths, ledger_in_checkout=True)
    peak: list[int] = []

    def on_tick(n: int) -> None:
        peak.append(len(spawner.running()))
        for key in spawner.running():
            if n >= 2:
                spawner.complete_bundle(key)

    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1"), _bundle(B, "DW-2")],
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
    assert max(peak) == 1
    holds = [
        r for r in _records(engine, "admission-held") if r["reason"] == HOLD_LEDGER_IN_CHECKOUT
    ]
    assert [r["story_key"] for r in holds] == [KB]
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == state.tasks[KB].phase == Phase.DONE
    entries = ledger_entries(paths)
    assert not entries["DW-1"].open and not entries["DW-2"].open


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


def test_nested_auto_sweep_stays_sequential_and_journals_coordinator_unavailable(
    project_v7_store_repo,
):
    """A v7 sweep running nested inside another run's `run()` frame (an auto-sweep)
    never fans out, whatever `max_parallel` says: the spawner is never called,
    the bundle is driven in-process by its own dev session, and exactly one
    `coordinator-unavailable` row names `nested-sweep`.
    Ablation (performed): drop the `_is_nested` arm of
    `_coordination_unavailable_reason` -> FAILED (the bundle is dispatched to
    the spawner and the coordinator waits on that worker until the tick
    clock's guard raises "deadlock")."""
    paths, topology = _store_ledger(project_v7_store_repo, ("DW-1",))
    spawner = SweepBundleSpawner(paths)
    engine = _coordinator(
        paths,
        topology,
        [_bundle(A, "DW-1")],
        spawner=spawner,
        clock=TickClock(),
        script=(_bw_dev_effect(paths, A),),
    )

    token = _run_depth.set(1)  # an outer engine's run() frame
    try:
        summary = engine.run()
    finally:
        _run_depth.reset(token)

    assert not summary.paused and not summary.crashed, summary.crash_error
    assert spawner.requests == []
    assert _records(engine, "worker-dispatched") == []
    assert [r["reason"] for r in _records(engine, "coordinator-unavailable")] == ["nested-sweep"]
    starts = [r["role"] for r in _records(engine, "session-start")]
    assert starts == ["triage", "dev"]  # the bundle's own dev session, in-process
    state = load_state(engine.run_dir)
    assert state.tasks[KA].phase == Phase.DONE
    assert not ledger_entries(paths)["DW-1"].open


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
