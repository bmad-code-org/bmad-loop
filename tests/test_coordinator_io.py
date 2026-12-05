"""`coordinator_io`: the parallel coordinator's I/O half. `adopt_worker_unit` is
driven against a real worktree on the sandbox `project`, built by hand into a
saved worker run (no engine, no session); `ProcessWorkerSpawner` is pinned with
a recording `Popen`, so no process is ever started."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from bmad_loop import coordinator_io, envvars, platform_util, runs, statemachine, verify
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.workspace import unit_worktrees_dir

_PARENT = "20990101-000000-c0de"
_WORKER = "20990101-000001-beef"
_KEY = "1.1"
_BRANCH = "bmad-loop/unit-1.1"
_SPEC_REL = Path("_bmad-output") / "specs" / "spec-1.1.md"


def _worker_unit(project, *, phase: Phase = Phase.BUILT, worker_of: str | None = _PARENT):
    """A saved worker run of ``_PARENT`` holding one task for ``_KEY`` in ``phase``
    with a real worktree (and an untracked spec inside it) at the worker run's
    unit worktree path. Returns (worker_dir, parent_dir, src, base)."""
    repo = project.project
    base = verify.rev_parse_head(repo)
    worker_dir = runs.run_dir_for(repo, _WORKER)
    parent_dir = runs.run_dir_for(repo, _PARENT)
    src = unit_worktrees_dir(worker_dir) / safe_segment(_KEY)
    src.parent.mkdir(parents=True)
    parent_dir.mkdir(parents=True)
    verify.worktree_add(repo, src, _BRANCH, base)
    commit = verify.rev_parse_head(src)
    spec = src / _SPEC_REL
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("---\nstatus: done\n---\n", encoding="utf-8")
    task = StoryTask(story_key=_KEY, epic=1, phase=phase)
    task.worktree_path = str(src)
    task.worktree_identity = root_identity_record(src)
    task.branch = _BRANCH
    task.commit_sha = commit
    task.dispatch_base = base
    task.spec_file = str(spec)
    state = RunState(
        run_id=_WORKER,
        project=str(repo),
        started_at="x",
        source="tickets",
        target_branch="main",
        worker_of=worker_of,
        story_filter=_KEY,
        worker_base=base,
        finished=True,
    )
    state.tasks[_KEY] = task
    save_state(worker_dir, state)
    return worker_dir, parent_dir, src, base


def _adopt(project, worker_dir, parent_dir, *, seq: int | None = 3, base: str | None = None):
    return coordinator_io.adopt_worker_unit(
        project=project.project,
        parent_run_dir=parent_dir,
        parent_run_id=_PARENT,
        worker_run_dir=worker_dir,
        story_key=_KEY,
        dispatch_seq=seq,
        dispatch_base=base,
    )


def _registered(project) -> list[Path]:
    return [p.resolve() for p in verify.worktree_list(project.project)]


def _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before: bytes):
    assert src.is_dir()
    assert not (unit_worktrees_dir(parent_dir) / safe_segment(_KEY)).exists()
    assert src.resolve() in _registered(project)
    assert (worker_dir / "state.json").read_bytes() == state_before
    assert not [e for e in Journal(worker_dir).entries() if e.get("kind") == "worker-handoff"]


# ------------------------------------------------------------------ adoption


def test_adopt_moves_the_worktree_and_rehomes_the_task(project):
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()
    old = load_state(worker_dir).tasks[_KEY]

    task = _adopt(project, worker_dir, parent_dir, seq=7, base=base)

    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    assert Path(task.worktree_path or "") == dst
    assert dst.is_dir() and not src.exists()
    assert dst.resolve() in _registered(project)
    assert src.resolve() not in _registered(project)
    assert task.worktree_identity == root_identity_record(dst)
    # the spec moved with the tree and its spelling followed it
    assert task.spec_file is not None and Path(task.spec_file) == dst / _SPEC_REL
    assert Path(task.spec_file).is_file()
    # the coordinator's dispatch pins, the worker's build facts
    assert task.dispatch_seq == 7 and task.dispatch_base == base
    assert task.phase == Phase.BUILT
    assert task.branch == old.branch == _BRANCH and task.commit_sha == old.commit_sha
    assert verify.current_branch(dst) == _BRANCH
    # the worker run: state.json untouched, one handoff pointer journaled
    assert (worker_dir / "state.json").read_bytes() == state_before
    [handoff] = [e for e in Journal(worker_dir).entries() if e.get("kind") == "worker-handoff"]
    assert handoff["parent_run"] == _PARENT and handoff["story_key"] == _KEY
    assert handoff["from_worktree"] == str(src) and handoff["worktree"] == str(dst)


def test_adopt_keeps_the_workers_dispatch_base_when_none_is_given(project):
    worker_dir, parent_dir, _src, base = _worker_unit(project)

    task = _adopt(project, worker_dir, parent_dir, seq=None, base=None)

    assert task.dispatch_base == base and task.dispatch_seq is None


def test_adopt_refuses_a_foreign_worker(project):
    worker_dir, parent_dir, src, base = _worker_unit(project, worker_of="20990101-000009-dead")
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="not a worker of"):
        _adopt(project, worker_dir, parent_dir, base=base)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_refuses_an_escalated_unit(project):
    """Ablation (performed): make `statemachine.check_worker_adoption` a no-op
    and the ESCALATED unit is adopted — `pytest.raises` FAILS (DID NOT RAISE)."""
    worker_dir, parent_dir, src, base = _worker_unit(project, phase=Phase.ESCALATED)
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="built or deferred"):
        _adopt(project, worker_dir, parent_dir, base=base)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adoption_phase_gate_is_the_statemachine_rule():
    statemachine.check_worker_adoption(_KEY, Phase.BUILT)
    statemachine.check_worker_adoption(_KEY, Phase.DEFERRED)
    with pytest.raises(statemachine.IllegalTransition):
        statemachine.check_worker_adoption(_KEY, Phase.ESCALATED)


def test_adopt_refuses_a_dispatch_base_mismatch(project):
    worker_dir, parent_dir, src, _base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="not its dispatch base"):
        _adopt(project, worker_dir, parent_dir, base="f" * 40)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_tolerates_a_tree_a_crashed_adoption_already_moved(project):
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "worktree", "move", str(src), str(dst)],
        cwd=project.project,
        check=True,
        capture_output=True,
    )
    assert not src.exists() and dst.is_dir()

    task = _adopt(project, worker_dir, parent_dir, seq=2, base=base)

    assert Path(task.worktree_path or "") == dst and dst.is_dir()
    assert task.spec_file is not None and Path(task.spec_file) == dst / _SPEC_REL
    assert task.dispatch_seq == 2
    [handoff] = [e for e in Journal(worker_dir).entries() if e.get("kind") == "worker-handoff"]
    assert handoff["worktree"] == str(dst)


def test_adopt_refuses_a_tree_gone_from_both_places(project):
    """A BUILT unit needs its tree to integrate: gone from both places, it is
    refused.
    Ablation (performed): drop the ``Phase.DEFERRED`` gate on the torn-down arm
    — the BUILT unit is adopted unmounted and this FAILS (DID NOT RAISE)."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    verify.worktree_remove(project.project, src, force=True)
    assert not src.exists()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="is gone"):
        _adopt(project, worker_dir, parent_dir, base=base)


def test_adopt_admits_a_deferred_unit_its_worker_tore_down(project):
    """Under ``keep_failed = false`` a worker's DEFERRED unit has its tree
    removed by the worker itself: it lands nothing, so it is adopted unmounted,
    its spec spelling still anchored on the gone mount, and the handoff row
    records the empty mount.
    Ablation (performed): drop the torn-down arm — the adoption raises "is gone"
    and this FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project, phase=Phase.DEFERRED)
    verify.worktree_remove(project.project, src, force=True)
    assert not src.exists()

    task = _adopt(project, worker_dir, parent_dir, seq=4, base=base)

    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    assert task.phase == Phase.DEFERRED
    assert task.worktree_path == "" and task.worktree_identity is None
    assert task.spec_file is not None and Path(task.spec_file) == src / _SPEC_REL
    assert task.dispatch_seq == 4 and task.dispatch_base == base
    assert not dst.exists()
    [handoff] = [e for e in Journal(worker_dir).entries() if e.get("kind") == "worker-handoff"]
    assert handoff["from_worktree"] == str(src) and handoff["worktree"] == ""


def test_adopt_raises_an_io_fault_as_an_adoption_error_with_the_tree_moved_back(
    project, monkeypatch
):
    """An OSError after the move (here the handoff journal write: a full disk)
    moves the tree back and is raised as `WorkerAdoptionError`, the coordinator's
    one refusal to drain on.
    Ablation (performed): drop the OSError/ValueError normalization — the bare
    OSError escapes and `pytest.raises` FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()

    def full_disk(*_a, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(coordinator_io, "_journal_handoff", full_disk)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="No space left") as exc:
        _adopt(project, worker_dir, parent_dir, base=base)

    assert isinstance(exc.value.__cause__, OSError)
    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_raises_an_unparseable_worker_state_as_an_adoption_error(project):
    worker_dir, parent_dir, _src, base = _worker_unit(project)
    (worker_dir / "state.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="JSONDecodeError"):
        _adopt(project, worker_dir, parent_dir, base=base)


def test_adopt_lets_a_non_exception_propagate_with_the_tree_moved_back(project, monkeypatch):
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()

    def interrupted(*_a, **_kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(coordinator_io, "_journal_handoff", interrupted)

    with pytest.raises(KeyboardInterrupt):
        _adopt(project, worker_dir, parent_dir, base=base)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_admits_a_deferred_unit(project):
    worker_dir, parent_dir, src, base = _worker_unit(project, phase=Phase.DEFERRED)

    task = _adopt(project, worker_dir, parent_dir, seq=1, base=base)

    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    assert task.phase == Phase.DEFERRED
    assert Path(task.worktree_path or "") == dst and dst.is_dir() and not src.exists()


# ------------------------------------------------------------------ spawner


class _FakeProc:
    def __init__(self, rc: int | None = None, pid: int = 424242):
        self.pid = pid
        self._rc = rc

    def poll(self) -> int | None:
        return self._rc


def _record_popen(monkeypatch) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []

    def fake(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return _FakeProc()

    monkeypatch.setattr(coordinator_io.subprocess, "Popen", fake)
    return calls


def _assert_launch_kwargs(kwargs: dict, project: Path, *, slot: int, slots: int) -> None:
    assert kwargs["cwd"] == project
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.STDOUT
    assert kwargs["env"][envvars.SLOT] == str(slot)
    assert kwargs["env"][envvars.SLOTS] == str(slots)
    for key, value in platform_util.detach_kwargs().items():
        assert kwargs[key] == value


def test_spawn_launches_a_detached_worker_run(project, monkeypatch):
    calls = _record_popen(monkeypatch)
    log = project.project / ".bmad-loop" / "runs" / _PARENT / "workers" / "1.1.log"
    base = "a" * 40
    req = coordinator_io.WorkerSpawnRequest(
        project=project.project,
        parent_run_id=_PARENT,
        unit=_KEY,
        base=base,
        run_id=_WORKER,
        slot=2,
        slots=3,
        log_path=log,
    )

    handle = coordinator_io.ProcessWorkerSpawner().spawn(req)

    [(argv, kwargs)] = calls
    assert argv == [
        sys.executable,
        "-m",
        "bmad_loop",
        "run",
        "--project",
        str(project.project),
        "--worker-of",
        _PARENT,
        "--worker-unit",
        _KEY,
        "--worker-base",
        base,
        "--run-id",
        _WORKER,
    ]
    _assert_launch_kwargs(kwargs, project.project, slot=2, slots=3)
    assert log.is_file()
    assert handle.run_id == _WORKER and handle.pid == 424242 and handle.proc is not None


def test_resume_relaunches_a_worker_run(project, monkeypatch):
    calls = _record_popen(monkeypatch)
    log = project.project / ".bmad-loop" / "runs" / _PARENT / "workers" / "1.1.log"

    handle = coordinator_io.ProcessWorkerSpawner().resume(
        project.project, _WORKER, log, slot=1, slots=4
    )

    [(argv, kwargs)] = calls
    assert argv == [
        sys.executable,
        "-m",
        "bmad_loop",
        "resume",
        "--project",
        str(project.project),
        _WORKER,
    ]
    _assert_launch_kwargs(kwargs, project.project, slot=1, slots=4)
    assert log.is_file()
    assert handle.run_id == _WORKER and handle.pid == 424242


def test_worker_log_path_is_under_the_coordinator_run(tmp_path):
    assert coordinator_io.worker_log_path(tmp_path, "a/b") == (
        tmp_path / "workers" / f"{safe_segment('a/b')}.log"
    )


def test_liveness_reads_an_owned_proc_else_the_run(tmp_path, monkeypatch):
    spawner = coordinator_io.ProcessWorkerSpawner()
    asked: list[Path] = []

    def engine_liveness(run_dir):
        asked.append(run_dir)
        return "unknown"

    monkeypatch.setattr(runs, "engine_liveness", engine_liveness)

    alive = coordinator_io.WorkerHandle(_WORKER, 1, _FakeProc(None))  # type: ignore[arg-type]
    dead = coordinator_io.WorkerHandle(_WORKER, 1, _FakeProc(0))  # type: ignore[arg-type]
    assert spawner.liveness(tmp_path, alive) == "alive"
    assert spawner.liveness(tmp_path, dead) == "dead"
    assert asked == []
    assert spawner.liveness(tmp_path, None) == "unknown"
    assert spawner.liveness(tmp_path, coordinator_io.WorkerHandle(_WORKER, 1)) == "unknown"
    assert asked == [tmp_path, tmp_path]


@pytest.mark.parametrize(("stopped", "want"), [(True, "stopped"), (False, "already-finished")])
def test_stop_maps_stop_run(tmp_path, monkeypatch, stopped, want):
    monkeypatch.setattr(runs, "stop_run", lambda _run_dir: stopped)

    assert coordinator_io.ProcessWorkerSpawner().stop(tmp_path) == want
