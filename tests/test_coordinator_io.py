"""`coordinator_io`: the parallel coordinator's I/O half. `adopt_worker_unit` is
driven against a real worktree on the sandbox `project`, built by hand into a
saved worker run (no engine, no session); `ProcessWorkerSpawner` is pinned with
a recording `Popen` for its launches. Only its stop tests start a process: a
sleeping python child standing in for a worker run, killed on teardown."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import git, submodule_source

from bmad_loop import (
    coordinator_io,
    envvars,
    platform_util,
    runs,
    statemachine,
    verify,
    workerrun,
)
from bmad_loop.engine import RunStopped
from bmad_loop.journal import Journal, load_state, save_state, state_lock
from bmad_loop.model import PAUSE_PLAN_CHECKPOINT, Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record, safe_segment
from bmad_loop.process_host import get_process_host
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


def _handoffs(worker_dir: Path) -> list[dict]:
    return [e for e in Journal(worker_dir).entries() if e.get("kind") == "worker-handoff"]


def _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before: bytes):
    """The worker's tree still stands, registered, at ``src``; nothing reached
    the parent's ``worktrees/``; the worker run is untouched and unjournaled."""
    assert src.is_dir()
    assert not (unit_worktrees_dir(parent_dir) / safe_segment(_KEY)).exists()
    assert src.resolve() in _registered(project)
    assert (worker_dir / "state.json").read_bytes() == state_before
    assert not _handoffs(worker_dir)


# ------------------------------------------------------------------ adoption


def test_adopt_takes_the_worktree_in_place(project):
    """The coordinator adopts the worker's tree where the worker built it: the
    copy keeps the worker's path and identity, its spec spelling is not
    re-homed, and nothing appears under the parent's ``worktrees/``."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()
    old = load_state(worker_dir).tasks[_KEY]

    task = _adopt(project, worker_dir, parent_dir, seq=7, base=base)

    assert task.worktree_path == str(src)
    assert old.worktree_identity is not None
    assert task.worktree_identity == old.worktree_identity
    assert src.is_dir() and src.resolve() in _registered(project)
    assert not unit_worktrees_dir(parent_dir).exists()
    # the spec stays in the worker's tree and its spelling with it
    assert task.spec_file is not None and Path(task.spec_file) == src / _SPEC_REL
    assert Path(task.spec_file).is_file()
    # the coordinator's dispatch pins, the worker's build facts
    assert task.dispatch_seq == 7 and task.dispatch_base == base
    assert task.phase == Phase.BUILT
    assert task.branch == old.branch == _BRANCH and task.commit_sha == old.commit_sha
    assert verify.current_branch(src) == _BRANCH
    # the worker run: state.json untouched, one handoff pointer journaled
    assert (worker_dir / "state.json").read_bytes() == state_before
    [handoff] = _handoffs(worker_dir)
    assert handoff["parent_run"] == _PARENT and handoff["story_key"] == _KEY
    assert handoff["from_worktree"] == handoff["worktree"] == str(src)


def _tree_listing(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def test_adopt_in_place_replay_is_idempotent(project):
    """A replayed adoption (the coordinator crashed before saving its copy)
    yields the same copy, touches neither the tree nor git's worktree list, and
    journals no second handoff row.
    Ablation (performed): drop the replay dedupe in `_journal_handoff` — a
    second ``worker-handoff`` row lands and the one-row unpack FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()

    first = _adopt(project, worker_dir, parent_dir, seq=3, base=base)
    listing = _tree_listing(src)
    worktrees = git(project.project, "worktree", "list", "--porcelain")
    second = _adopt(project, worker_dir, parent_dir, seq=3, base=base)

    assert first.to_dict() == second.to_dict()
    assert second.worktree_path == str(src)
    [handoff] = _handoffs(worker_dir)
    assert handoff["worktree"] == str(src)
    assert _tree_listing(src) == listing
    assert git(project.project, "worktree", "list", "--porcelain") == worktrees
    assert (worker_dir / "state.json").read_bytes() == state_before


def test_adopt_surfaces_an_unreadable_worker_journal(project):
    """A worker journal that cannot be read (invalid UTF-8) defeats the handoff
    dedupe: the row is still appended, and ``on_degrade`` receives the reason —
    called once the worker's state lock is released (taking another run's lock
    inside it would raise). A readable journal reports nothing.

    Ablations (performed): drop the degrade return in `_journal_handoff` — the
    callback is never called and the one-reason unpack FAILS; call
    ``on_degrade`` inside the worker's state lock — the callback's lock RAISES."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    reasons: list[str] = []

    def on_degrade(reason: str) -> None:
        with state_lock(parent_dir):  # RuntimeError while the worker's lock is held
            reasons.append(reason)

    clean = coordinator_io.adopt_worker_unit(
        project=project.project,
        parent_run_dir=parent_dir,
        parent_run_id=_PARENT,
        worker_run_dir=worker_dir,
        story_key=_KEY,
        dispatch_seq=3,
        dispatch_base=base,
        on_degrade=on_degrade,
    )
    assert reasons == []
    journal = worker_dir / "journal.jsonl"
    with journal.open("ab") as f:
        f.write(b'{"kind": "note", "text": "\xff\xfe"}\n')
    replay = coordinator_io.adopt_worker_unit(
        project=project.project,
        parent_run_dir=parent_dir,
        parent_run_id=_PARENT,
        worker_run_dir=worker_dir,
        story_key=_KEY,
        dispatch_seq=3,
        dispatch_base=base,
        on_degrade=on_degrade,
    )

    assert replay.to_dict() == clean.to_dict()
    [reason] = reasons
    assert _WORKER in reason and "could not be read" in reason
    # the unread journal could not dedupe: a second handoff row landed
    assert journal.read_bytes().count(b'"kind": "worker-handoff"') == 2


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


def _legacy_move(project, src: Path, dst: Path) -> None:
    """Move the worker's tree to ``dst`` with git itself, as an adoption by an
    earlier binary did before it crashed (the legacy shape)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    git(project.project, "worktree", "move", str(src), str(dst))
    assert not src.exists() and dst.is_dir()


def test_adopt_tolerates_a_tree_a_crashed_adoption_already_moved(project):
    """The legacy shape: an earlier binary moved the tree under the parent run
    and crashed. The retry accepts the moved tree and re-homes the copy onto it."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    _legacy_move(project, src, dst)

    task = _adopt(project, worker_dir, parent_dir, seq=2, base=base)

    assert Path(task.worktree_path or "") == dst and dst.is_dir()
    assert task.worktree_identity == root_identity_record(dst)
    assert task.spec_file is not None and Path(task.spec_file) == dst / _SPEC_REL
    assert task.dispatch_seq == 2
    [handoff] = _handoffs(worker_dir)
    assert handoff["from_worktree"] == str(src) and handoff["worktree"] == str(dst)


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
    [handoff] = _handoffs(worker_dir)
    assert handoff["from_worktree"] == str(src) and handoff["worktree"] == ""


def test_adopt_raises_an_io_fault_as_an_adoption_error_with_the_tree_untouched(
    project, monkeypatch
):
    """An OSError during adoption (here the handoff journal write: a full disk)
    is raised as `WorkerAdoptionError`, the coordinator's one refusal to drain
    on; the tree never moved, so it still stands registered where the worker
    built it.
    Ablation (performed): drop OSError from the normalization's except tuple —
    the bare OSError escapes and `pytest.raises` FAILS."""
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


def test_adopt_lets_a_non_exception_propagate_with_the_tree_untouched(project, monkeypatch):
    """A KeyboardInterrupt mid-adoption is a stop, never a refused unit: it
    propagates as is, the tree untouched where the worker built it.
    Ablation (performed): widen the normalization to ``BaseException`` — the
    interrupt is raised as `WorkerAdoptionError` and `pytest.raises` FAILS."""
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

    assert task.phase == Phase.DEFERRED
    assert task.worktree_path == str(src) and src.is_dir()
    assert src.resolve() in _registered(project)
    assert not unit_worktrees_dir(parent_dir).exists()


def _rewrite_worker(worker_dir: Path, edit) -> bytes:
    """Load the saved worker state, apply ``edit`` and save it; return the bytes."""
    state = load_state(worker_dir)
    edit(state)
    save_state(worker_dir, state)
    return (worker_dir / "state.json").read_bytes()


def test_adopt_raises_a_worker_state_schema_fault_as_an_adoption_error(project):
    """A worker `state.json` missing a required field makes `load_state` raise
    `KeyError`; adoption refuses with `WorkerAdoptionError`, nothing moved, so
    the coordinator drains on it instead of crashing out of its poll.
    Ablation (performed): drop the `load_state` normalization — the bare
    KeyError escapes and `pytest.raises` FAILS."""
    import json

    worker_dir, parent_dir, src, base = _worker_unit(project)
    raw = json.loads((worker_dir / "state.json").read_text(encoding="utf-8"))
    del raw["started_at"]
    (worker_dir / "state.json").write_text(json.dumps(raw), encoding="utf-8")
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="KeyError") as exc:
        _adopt(project, worker_dir, parent_dir, base=base)

    assert isinstance(exc.value.__cause__, KeyError)
    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_refuses_a_mounted_unit_with_no_recorded_dispatch_base(project):
    """The parent expects base A and the worker recorded none for a unit it
    built in a worktree: refused, never stamped with A.
    Ablation (performed): restore the `task.dispatch_base and` guard — the unit
    is adopted carrying A and `pytest.raises` FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)

    def no_base(state: RunState) -> None:
        state.tasks[_KEY].dispatch_base = None

    state_before = _rewrite_worker(worker_dir, no_base)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="with no recorded base"):
        _adopt(project, worker_dir, parent_dir, base=base)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_admits_an_unmounted_deferred_unit_with_no_dispatch_base(project):
    """A unit DEFERRED before its worktree opened built nothing and recorded no
    base: it is still adopted, unmounted."""
    worker_dir, parent_dir, src, base = _worker_unit(project, phase=Phase.DEFERRED)
    verify.worktree_remove(project.project, src, force=True)

    def never_mounted(state: RunState) -> None:
        task = state.tasks[_KEY]
        task.dispatch_base = None
        task.worktree_path = ""
        task.worktree_identity = None

    _rewrite_worker(worker_dir, never_mounted)

    task = _adopt(project, worker_dir, parent_dir, seq=5, base=base)

    assert task.phase == Phase.DEFERRED and not task.worktree_path
    assert task.dispatch_seq == 5


def test_adopt_in_place_ignores_an_occupied_destination(project):
    """With the worker's tree still in place, a directory at the legacy
    destination ``<parent>/worktrees/<key>`` is never used: the tree is taken in
    place and the directory is left as it was found.
    Ablation (performed): re-insert the move after the in-place check — git
    moves the tree INSIDE the directory, leaving ``src`` gone, and this FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.mkdir(parents=True)

    task = _adopt(project, worker_dir, parent_dir, base=base)

    assert task.worktree_path == str(src)
    assert src.is_dir() and src.resolve() in _registered(project)
    assert dst.is_dir() and list(dst.iterdir()) == []
    [handoff] = _handoffs(worker_dir)
    assert handoff["worktree"] == str(src)


def test_adopt_refuses_a_swapped_in_place_tree(project):
    """Another registered worktree (on another branch) standing at the worker's
    recorded path is not the tree the worker built. It was created while the
    worker's tree still stood, so its inode differs: the inode check refuses it
    — registration alone would pass it, and in place the branch check runs only
    without a recorded identity.
    Ablation (performed): drop the `_check_worker_mount` call in the in-place
    arm — the substitute is adopted and `pytest.raises` FAILS (DID NOT RAISE);
    drop only the inode comparison — likewise adopted, so the refusal is the
    inode check's."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    other = worker_dir / "other"
    verify.worktree_add(project.project, other, "someone-else", base)
    recorded = load_state(worker_dir).tasks[_KEY].worktree_identity
    other_identity = root_identity_record(other)
    if recorded is None or other_identity is None:
        pytest.skip("this filesystem pins no mount identity")
    assert recorded[1] != other_identity[1]
    verify.worktree_remove(project.project, src, force=True)
    git(project.project, "worktree", "move", str(other), str(src))
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="another inode"):
        _adopt(project, worker_dir, parent_dir, base=base)

    assert verify.current_branch(src) == "someone-else"
    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_refuses_a_symlink_at_the_in_place_tree(project):
    """A symlink standing at the worker's recorded path is not the worker's
    tree, wherever it points: refused, nothing journaled.
    Ablation (performed): drop the `_check_worker_mount` call in the in-place
    arm — the link is adopted as the mount and `pytest.raises` FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    state_before = (worker_dir / "state.json").read_bytes()
    verify.worktree_remove(project.project, src, force=True)
    target = worker_dir / "elsewhere"
    target.mkdir()
    try:
        src.symlink_to(target, target_is_directory=True)
    except OSError as e:  # Windows without SeCreateSymbolicLink / developer mode
        pytest.skip(f"cannot create a symlink here: {e}")

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="is a symlink"):
        _adopt(project, worker_dir, parent_dir, base=base)

    assert src.is_symlink()
    assert not unit_worktrees_dir(parent_dir).exists()
    assert (worker_dir / "state.json").read_bytes() == state_before
    assert not _handoffs(worker_dir)


def _forget_identity(worker_dir: Path) -> None:
    """Clear the saved mount identity, as an unpinnable mount records it."""

    def edit(state: RunState) -> None:
        state.tasks[_KEY].worktree_identity = None

    _rewrite_worker(worker_dir, edit)


def test_adopt_in_place_without_identity_accepts_the_workers_tree(project):
    """With no recorded identity (an unpinnable mount), the worker's own tree
    at its recorded path — registered, its branch checked out there — is
    adopted in place, the copy recording no identity either."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    _forget_identity(worker_dir)

    task = _adopt(project, worker_dir, parent_dir, base=base)

    assert task.worktree_path == str(src) and task.worktree_identity is None
    [handoff] = _handoffs(worker_dir)
    assert handoff["worktree"] == str(src)


def test_adopt_in_place_without_identity_refuses_another_worktree(project):
    """With no recorded identity, a registered worktree of the same repository
    on another branch standing at the worker's recorded path is not the
    worker's tree: the branch check refuses it.
    Ablation (performed): skip the branch check whenever ``moved`` is False
    (not only with an identity) — the substitute passes the registration check,
    is adopted and `pytest.raises` FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    _forget_identity(worker_dir)
    verify.worktree_remove(project.project, src, force=True)
    verify.worktree_add(project.project, src, "someone-else", base)
    state_before = (worker_dir / "state.json").read_bytes()

    with pytest.raises(coordinator_io.WorkerAdoptionError, match=f"unit branch {_BRANCH}"):
        _adopt(project, worker_dir, parent_dir, base=base)

    _assert_nothing_moved(project, worker_dir, parent_dir, src, state_before)


def test_adopt_retry_refuses_a_plain_directory_at_the_destination(project):
    """Legacy shape. The source is gone and an ordinary directory sits at the
    destination: it is not a registered worktree, so the retry refuses. The
    saved identity is cleared so the refusal does not depend on the filesystem
    pinning one.
    Ablation (performed): drop the `_check_moved_mount` call in the legacy arm —
    the directory is adopted as the mount and `pytest.raises` FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    _forget_identity(worker_dir)
    verify.worktree_remove(project.project, src, force=True)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.mkdir(parents=True)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="not a registered worktree"):
        _adopt(project, worker_dir, parent_dir, base=base)

    assert not _handoffs(worker_dir)


def test_adopt_retry_refuses_a_destination_of_another_inode(project):
    """Legacy shape. A directory at the destination that is not the inode the
    worker recorded refuses. It is created while the source still stands, so
    the two cannot share an inode.
    Ablation (performed): drop the inode comparison in `_check_worker_mount` —
    the registration check refuses instead ("not a registered worktree") and
    this FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.mkdir(parents=True)
    src_identity, dst_identity = root_identity_record(src), root_identity_record(dst)
    if src_identity is None or dst_identity is None:
        pytest.skip("this filesystem pins no mount identity")
    assert src_identity[1] != dst_identity[1]
    verify.worktree_remove(project.project, src, force=True)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="another inode"):
        _adopt(project, worker_dir, parent_dir, base=base)


def test_adopt_retry_without_identity_refuses_another_worktree_at_the_destination(project):
    """Legacy shape. With no recorded identity, a registered worktree of the
    same repository on another branch at the destination is not the worker's
    tree: the branch check refuses it.
    Ablation (performed): skip the branch check for the moved tree too (return
    after the registration check whenever no identity gate applies) — the
    substitute passes the registration check, is adopted and `pytest.raises`
    FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    _forget_identity(worker_dir)
    verify.worktree_remove(project.project, src, force=True)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.parent.mkdir(parents=True)
    verify.worktree_add(project.project, dst, "someone-else", base)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match=f"unit branch {_BRANCH}"):
        _adopt(project, worker_dir, parent_dir, base=base)

    assert not _handoffs(worker_dir)


def test_adopt_retry_without_identity_accepts_the_moved_tree(project):
    """Legacy shape. With no recorded identity, the worker's own moved tree —
    registered at the destination with its branch checked out — is still
    adopted.
    Ablation (performed): refuse in `_check_worker_mount` whenever the identity
    is missing — this FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    _forget_identity(worker_dir)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    _legacy_move(project, src, dst)

    task = _adopt(project, worker_dir, parent_dir, base=base)

    assert Path(task.worktree_path or "") == dst


def test_adopt_retry_refuses_a_moved_tree_git_does_not_register(project):
    """Legacy shape. The worker's own tree (same inode) sits at the destination
    but git's admin entry still names the source — a rename git never recorded.
    The retry refuses and names `git worktree repair`.
    Ablation (performed): drop the registration check in `_check_worker_mount`
    — the branch check then refuses on the stale admin path instead ("its branch
    checkout cannot be resolved") and the `git worktree repair` match FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dst = unit_worktrees_dir(parent_dir) / safe_segment(_KEY)
    dst.parent.mkdir(parents=True)
    src.rename(dst)

    with pytest.raises(coordinator_io.WorkerAdoptionError, match="git worktree repair"):
        _adopt(project, worker_dir, parent_dir, base=base)

    assert not _handoffs(worker_dir)


def _add_submodule(src: Path, tmp_path: Path) -> Path:
    """Initialize a submodule in the worktree ``src``, as a build can; return
    its populated checkout, which tracks one file, ``README``."""
    sub = submodule_source(tmp_path / "sub", "README", "sub\n")
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(src),
            "submodule",
            "add",
            "-q",
            str(sub),
            "vendor/sub",
        ],
        check=True,
        capture_output=True,
    )
    checkout = src / "vendor" / "sub"
    assert (checkout / "README").is_file()
    return checkout


def test_adopt_takes_a_submodule_checkout_in_place(project, tmp_path):
    """A build that initialized a submodule leaves a worktree git refuses to
    move at any force level. Adoption never moves it: the tree is taken in
    place, still registered and on its branch, the submodule checkout and its
    uncommitted edit intact.
    Ablation (performed): re-insert ``verify.worktree_move(worker.code_root,
    src, dst)`` (with ``dst.parent.mkdir``) after the in-place check — git
    refuses ("working trees containing submodules cannot be moved"), the
    adoption raises and this FAILS."""
    worker_dir, parent_dir, src, base = _worker_unit(project)
    dirty = _add_submodule(src, tmp_path) / "README"
    dirty.write_text("uncommitted\n", encoding="utf-8")
    state_before = (worker_dir / "state.json").read_bytes()
    recorded = load_state(worker_dir).tasks[_KEY].worktree_identity

    task = _adopt(project, worker_dir, parent_dir, base=base)

    assert task.worktree_path == str(src)
    assert task.worktree_identity == recorded
    assert src.resolve() in _registered(project)
    holder = verify.branch_checkout_path(project.project, _BRANCH)
    assert holder is not None and holder.resolve() == src.resolve()
    status = subprocess.run(["git", "-C", str(src), "status"], capture_output=True, check=False)
    assert status.returncode == 0
    assert dirty.read_text(encoding="utf-8") == "uncommitted\n"
    assert not unit_worktrees_dir(parent_dir).exists()
    assert (worker_dir / "state.json").read_bytes() == state_before
    [handoff] = _handoffs(worker_dir)
    assert handoff["worktree"] == str(src)


def test_republish_publishes_a_finished_workers_missing_outcome(project):
    """A finished BUILT worker with no `worker-outcome.json` gets the outcome its
    own state builds; a second call, with the file there, writes nothing.
    Ablation (performed): drop the `write_worker_outcome` call — no outcome is
    read back and this FAILS."""
    worker_dir, _parent_dir, _src, _base = _worker_unit(project)
    assert workerrun.read_worker_outcome(worker_dir) is None

    phase = coordinator_io.republish_worker_outcome(
        worker_dir, parent_run_id=_PARENT, story_key=_KEY
    )

    assert phase == "built"
    outcome = workerrun.read_worker_outcome(worker_dir)
    assert outcome == workerrun.build_worker_outcome(load_state(worker_dir))
    written = (worker_dir / workerrun.WORKER_OUTCOME_FILE).read_bytes()
    again = coordinator_io.republish_worker_outcome(
        worker_dir, parent_run_id=_PARENT, story_key=_KEY
    )
    assert again is None
    assert (worker_dir / workerrun.WORKER_OUTCOME_FILE).read_bytes() == written


def _plan_paused_outcome(worker_dir: Path) -> bytes:
    """Publish the outcome of the worker paused at a plan checkpoint, its task
    short of BUILT and the run unfinished; returns the outcome's bytes."""

    def edit(state: RunState) -> None:
        state.finished = False
        state.tasks[_KEY].phase = Phase.DEV_VERIFY
        state.record_pause("plan checkpoint: review the spec", PAUSE_PLAN_CHECKPOINT, _KEY)

    _rewrite_worker(worker_dir, edit)
    paused = load_state(worker_dir)
    workerrun.write_worker_outcome(worker_dir, workerrun.build_worker_outcome(paused))
    return (worker_dir / workerrun.WORKER_OUTCOME_FILE).read_bytes()


def test_republish_replaces_a_stale_paused_outcome_of_a_finished_worker(project):
    """The worker paused at a plan checkpoint and published that outcome; the
    operator's `resume <worker>` approved it, and it saved its finished BUILT
    state but died before rewriting the outcome. The stale paused outcome is
    replaced by the one its finished state builds.
    Ablation (performed): restore the early return on any existing outcome — the
    stale pause stays, None is returned and this FAILS."""
    worker_dir, _parent_dir, _src, _base = _worker_unit(project)
    _plan_paused_outcome(worker_dir)

    def finished(state: RunState) -> None:
        state.clear_pause()
        state.finished = True
        state.tasks[_KEY].phase = Phase.BUILT

    _rewrite_worker(worker_dir, finished)

    phase = coordinator_io.republish_worker_outcome(
        worker_dir, parent_run_id=_PARENT, story_key=_KEY
    )

    assert phase == "built"
    outcome = workerrun.read_worker_outcome(worker_dir)
    assert outcome == workerrun.build_worker_outcome(load_state(worker_dir))
    assert outcome is not None and outcome["pause"] is None and outcome["finished"] is True


def test_republish_keeps_the_paused_outcome_of_a_worker_still_paused(project):
    """A worker still paused at its plan checkpoint (unfinished, its task short
    of BUILT) keeps its paused outcome byte for byte: the approval stays the
    operator's.
    Ablation (performed): drop both the `finished` and the BUILT/DEFERRED
    clauses of the qualification — the paused outcome is overwritten and this
    FAILS."""
    worker_dir, _parent_dir, _src, _base = _worker_unit(project)
    paused = _plan_paused_outcome(worker_dir)

    phase = coordinator_io.republish_worker_outcome(
        worker_dir, parent_run_id=_PARENT, story_key=_KEY
    )

    assert phase is None
    assert (worker_dir / workerrun.WORKER_OUTCOME_FILE).read_bytes() == paused


@pytest.mark.parametrize("case", ["unfinished", "foreign", "other-unit", "escalated"])
def test_republish_writes_nothing_for_a_worker_that_does_not_qualify(project, case):
    """Only a finished worker of this coordinator, scoped to this unit, holding
    it BUILT or DEFERRED is republished.
    Ablation (performed): drop each clause of the qualification in turn — its
    case writes an outcome and FAILS."""
    worker_dir, _parent_dir, _src, _base = _worker_unit(project)

    def edit(state: RunState) -> None:
        if case == "unfinished":
            state.finished = False
        elif case == "foreign":
            state.worker_of = "20990101-000009-dead"
        elif case == "other-unit":
            state.story_filter = "9.9"
        else:
            state.tasks[_KEY].phase = Phase.ESCALATED

    _rewrite_worker(worker_dir, edit)

    phase = coordinator_io.republish_worker_outcome(
        worker_dir, parent_run_id=_PARENT, story_key=_KEY
    )

    assert phase is None
    assert not (worker_dir / workerrun.WORKER_OUTCOME_FILE).exists()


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
    """A worker whose engine published its pid is stopped as any run."""
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "alive")
    monkeypatch.setattr(runs, "stop_run", lambda _run_dir: stopped)

    assert coordinator_io.ProcessWorkerSpawner().stop(tmp_path, None, pid=0, identity=None) == want


# ------------------------------------------------------------------ liveness + stop


def _no_stop_run(run_dir: Path) -> bool:
    raise AssertionError(f"stop_run called for {run_dir}")


@pytest.fixture
def child() -> Iterator[subprocess.Popen[bytes]]:
    """A sleeping python child standing in for a launched worker process."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)


@pytest.mark.parametrize(
    ("observed", "pid_file", "handle", "recorded_alive", "want"),
    [
        ("alive", None, False, False, "alive"),
        ("unknown", None, False, False, "unknown"),
        ("dead", None, False, True, "unknown"),  # still composing: no pid file yet
        ("dead", "999", False, True, "unknown"),  # the previous engine's stale pid file
        ("dead", None, False, False, "dead"),  # the recorded process is gone
        ("dead", "4242", False, True, "dead"),  # its own pid file names it
        ("dead", None, True, True, "dead"),  # the launch handle's poll() governs
    ],
)
def test_worker_liveness_reads_a_recorded_pid_only_before_its_pid_file(
    tmp_path, monkeypatch, observed, pid_file, handle, recorded_alive, want
):
    """`worker_liveness` turns an observed ``dead`` into ``unknown`` only while
    no launch handle is held, the run's pid file does not name the recorded pid,
    and that pid still names the launched process; an exited worker reads dead.
    Ablations (performed): drop the `read_pid_identity(run_dir)[0] == pid`
    check — the own-pid-file row reads unknown and FAILS; drop the handle check
    — the handle row reads unknown and FAILS; drop the fallback altogether —
    the two unknown-from-dead rows read dead and FAIL."""
    if pid_file is not None:
        (tmp_path / runs.PID_FILE).write_text(f"{pid_file} 1.0", encoding="utf-8")
    probed: list[tuple[int, float | None]] = []

    def recorded(pid: int, identity: float | None) -> bool:
        probed.append((pid, identity))
        return recorded_alive

    monkeypatch.setattr(coordinator_io, "_recorded_pid_alive", recorded)
    monkeypatch.setattr(runs, "probe_liveness", lambda pid, identity: "dead")  # it exited
    held = coordinator_io.WorkerHandle(_WORKER, 4242, _FakeProc(0)) if handle else None  # type: ignore[arg-type]

    got = coordinator_io.worker_liveness(observed, tmp_path, pid=4242, identity=7.5, handle=held)

    assert got == want
    assert probed in ([], [(4242, 7.5)])
    assert coordinator_io.worker_liveness("dead", tmp_path, pid=0, identity=None) == "dead"


def test_worker_liveness_reprobes_a_pid_file_published_after_the_observed_read(
    tmp_path, monkeypatch
):
    """``observed`` read ``dead`` before the worker published its pid file; by
    the time `worker_liveness` reads the file it names the recorded pid. That
    earlier ``dead`` says nothing about the published engine, so the pid file
    is probed afresh and its ``alive`` governs.
    Ablation (performed): return ``observed`` when the pid file names the
    recorded pid (the old code) — the worker reads dead and this FAILS."""
    (tmp_path / runs.PID_FILE).write_text("4242 7.5", encoding="utf-8")
    probed: list[tuple[int, float | None]] = []

    def probe(pid: int, identity: float | None) -> str:
        probed.append((pid, identity))
        return "alive"

    monkeypatch.setattr(runs, "probe_liveness", probe)
    monkeypatch.setattr(coordinator_io, "_recorded_pid_alive", lambda pid, identity: False)

    assert coordinator_io.worker_liveness("dead", tmp_path, pid=4242, identity=7.5) == "alive"
    assert probed == [(4242, 7.5)]


def test_composed_worker_engine_waits_out_a_composer_mid_publication(tmp_path, child):
    """A composer that saved ``state.json`` holds the worker's state lock until
    its ``engine.pid`` lands (`runsetup.compose_run`). `composed_worker_engine`
    takes that lock, so it reads the pid file the composer publishes and
    probes the live engine it names, never the empty pid slot before it.
    Ablation (performed): read the pid file without taking `state_lock` — it
    reads ``("dead", None, None)`` and this FAILS."""
    held = threading.Event()

    def compose() -> None:
        with state_lock(tmp_path):
            held.set()
            time.sleep(0.5)
            runs.write_named_pid(tmp_path / runs.PID_FILE, child.pid)

    composer = threading.Thread(target=compose, daemon=True)
    composer.start()
    try:
        assert held.wait(30)
        liveness, pid, identity = coordinator_io.composed_worker_engine(tmp_path)
    finally:
        composer.join(30)

    assert (liveness, pid) == ("alive", child.pid)
    assert identity == runs.read_pid_identity(tmp_path)[1]


def test_composed_worker_engine_reads_dead_with_no_live_engine(tmp_path, child):
    """No pid file reads ``dead`` with no pid; a pid file naming an exited
    process reads ``dead`` with that pid; an unreadable one reads ``unknown``,
    never ``dead``."""
    assert coordinator_io.composed_worker_engine(tmp_path) == ("dead", None, None)
    runs.write_named_pid(tmp_path / runs.PID_FILE, child.pid)
    child.kill()
    child.wait(timeout=30)
    # `wait()` returns once the process object is signaled; Windows can still
    # enumerate the pid for a moment after, so poll the probe out of that window
    # (bounded) rather than reading it once.
    deadline = time.monotonic() + 10.0
    while (liveness := coordinator_io.composed_worker_engine(tmp_path))[0] == "alive":
        if time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert liveness[:2] == ("dead", child.pid)
    (tmp_path / runs.PID_FILE).unlink()
    (tmp_path / runs.PID_FILE).mkdir()  # a read fault, not an absence
    assert coordinator_io.composed_worker_engine(tmp_path) == ("unknown", None, None)


def test_workers_that_may_run_keeps_a_launch_that_composes_mid_check(tmp_path, monkeypatch):
    """A record with no pid whose run is not composed at the look, and is
    composed right after it (the launch publishes ``state.json`` between two
    looks), stays a key to stop or wait on: one look at composition decides,
    so the record is never judged uncomposed for the locked re-read and
    composed for the fence at once.
    Ablation (performed): look at `runs.is_run` once per arm — the second
    look reads the run composed, the record reads ``dead`` and is dropped,
    and this FAILS."""
    looks: list[str] = []

    def is_run(run_dir: Path) -> bool:
        looks.append(run_dir.name)
        return len(looks) > 1  # the launch composes right after the first look

    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    monkeypatch.setattr(runs, "is_run", is_run)
    state = RunState(run_id=_PARENT, project=str(tmp_path), started_at="now")
    state.workers = {"1.1": {"run_id": "r1", "slot": 1, "pid": 0, "state": "running"}}

    assert coordinator_io.workers_that_may_run(tmp_path, state) == (["1.1"], [])


def test_recorded_pid_alive_tells_a_reused_pid_from_the_launched_process(child):
    """The record's spawn identity is the reuse guard: the launched process
    reads alive under its own identity and gone under another one."""
    identity = get_process_host().identity(child.pid)
    if identity is None:
        pytest.skip("this host cannot read a process identity")

    assert coordinator_io._recorded_pid_alive(child.pid, identity)
    assert not coordinator_io._recorded_pid_alive(child.pid, identity + 1000.0)


@pytest.mark.parametrize("probe", ["liveness_of", "identity"])
def test_process_probes_let_a_hard_stop_through(monkeypatch, probe):
    """A stop signal landing mid-probe raises `RunStopped` out of the engine's
    handler; the probe helpers' fail-closed catch must not fold it into a
    liveness or identity answer, or the coordinator skips its hard-stop
    fan-out. Ablation (performed): drop either helper's ``except RunStopped``
    arm and its case FAILS (it returns True / None instead)."""

    class _Host:
        def liveness_of(self, pid, identity):
            raise RunStopped(graceful=False)

        def identity(self, pid):
            raise RunStopped(graceful=False)

    monkeypatch.setattr("bmad_loop.process_host.get_process_host", lambda: _Host())
    with pytest.raises(RunStopped):
        if probe == "liveness_of":
            coordinator_io._recorded_pid_alive(4242, 1.0)
        else:
            coordinator_io._launch_identity(4242)


def test_stop_terminates_a_launched_worker_before_its_pid_file(tmp_path, monkeypatch, child):
    """A fresh worker still composing (no state.json, no pid file) is stopped
    through its launch handle and reported ``stopped`` only once it is gone.
    Ablation (performed): revert `ProcessWorkerSpawner.stop` to
    `runs.stop_run`-only — `load_state` raises FileNotFoundError on the empty
    run dir, the process lives on, and this FAILS."""
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 1.0)
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)
    handle = coordinator_io.WorkerHandle(_WORKER, child.pid, child)

    outcome = coordinator_io.ProcessWorkerSpawner().stop(
        tmp_path, handle, pid=child.pid, identity=None
    )

    assert outcome == "stopped"
    assert child.poll() is not None


def test_stop_over_a_stale_pid_file_kills_the_relaunch_and_never_marks_it_stopped(
    tmp_path, monkeypatch, child
):
    """A resume relaunched a worker over its previous engine's dead pid file:
    `runs.stop_run` would mark the run ``stopped`` (and the relaunch would clear
    that and run on), so the relaunched process is terminated through its handle
    and the run state is never written.
    Ablation (performed): revert `ProcessWorkerSpawner.stop` to
    `runs.stop_run`-only — the stop_run guard trips, and this FAILS."""
    (tmp_path / runs.PID_FILE).write_text("999999 1.0", encoding="utf-8")
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)
    handle = coordinator_io.WorkerHandle(_WORKER, child.pid, child)

    outcome = coordinator_io.ProcessWorkerSpawner().stop(
        tmp_path, handle, pid=child.pid, identity=None
    )

    assert outcome == "stopped"
    assert child.poll() is not None
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == "{}"


def test_stop_refuses_a_recorded_pid_it_cannot_verify(tmp_path, monkeypatch, child):
    """Without a launch handle (``bmad-loop stop`` of a dead coordinator) and
    without a spawn identity, a live recorded pid cannot be proven the worker's:
    the stop raises `StopRunError` and sends no signal, never ``stopped``.
    Ablation (performed): drop the `identity is None` refusal — the child is
    terminated, ``stopped`` is returned, and this FAILS."""
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 1.0)
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)

    with pytest.raises(runs.StopRunError, match=f"worker pid {child.pid}"):
        coordinator_io.ProcessWorkerSpawner().stop(tmp_path, None, pid=child.pid, identity=None)

    assert child.poll() is None


def test_stop_terminates_a_verified_recorded_pid(tmp_path, monkeypatch, child):
    """Without a launch handle but with the record's spawn identity matching,
    the recorded pid is terminated and ``stopped`` once it is gone."""
    identity = get_process_host().identity(child.pid)
    if identity is None:
        pytest.skip("this host cannot read a process identity")
    reaper = threading.Thread(target=child.wait, daemon=True)  # not ours in production
    reaper.start()
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 1.0)
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)

    outcome = coordinator_io.ProcessWorkerSpawner().stop(
        tmp_path, None, pid=child.pid, identity=identity
    )

    assert outcome == "stopped"
    reaper.join(timeout=30)
    assert child.returncode is not None


def test_stop_of_an_exited_uncomposed_worker_is_already_finished(tmp_path, monkeypatch):
    """A launched worker that exited before composing has nothing left to stop."""
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)
    gone = coordinator_io.WorkerHandle(_WORKER, 1, _FakeProc(0))  # type: ignore[arg-type]

    spawner = coordinator_io.ProcessWorkerSpawner()
    assert spawner.stop(tmp_path, gone, pid=1, identity=None) == "already-finished"


def _unreadable_pid_file(run_dir: Path) -> None:
    """A composed run whose ``engine.pid`` exists but cannot be read."""
    (run_dir / runs.PID_FILE).mkdir()
    (run_dir / "state.json").write_text("{}", encoding="utf-8")
    assert runs.engine_liveness(run_dir) == "unknown" and runs.read_pid(run_dir) is None


def test_stop_terminates_a_launched_worker_whose_pid_file_cannot_be_read(
    tmp_path, monkeypatch, child
):
    """An unreadable pid file reads ``unknown``, and `runs.stop_run` could
    signal nothing through it yet would mark the run stopped: a worker this
    process launched is terminated through its handle instead, and reported
    ``stopped`` only once it is gone.
    Ablation (performed): route every non-``dead`` liveness to `runs.stop_run`
    (the old ``!= "dead"`` test) — the stop_run guard trips and this FAILS."""
    _unreadable_pid_file(tmp_path)
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 1.0)
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)
    handle = coordinator_io.WorkerHandle(_WORKER, child.pid, child)

    outcome = coordinator_io.ProcessWorkerSpawner().stop(
        tmp_path, handle, pid=child.pid, identity=None
    )

    assert outcome == "stopped"
    assert child.poll() is not None


def test_stop_refuses_an_unreadable_pid_file_with_no_launched_pid(tmp_path, monkeypatch):
    """With an unreadable pid file, no launch handle and no recorded pid,
    nothing names the worker's process: the stop refuses, never ``stopped``.
    Ablation (performed): drop the refusal — `runs.stop_run` is called (its
    guard trips with an AssertionError, not a StopRunError) and this FAILS."""
    _unreadable_pid_file(tmp_path)
    monkeypatch.setattr(runs, "stop_run", _no_stop_run)

    with pytest.raises(runs.StopRunError, match="pid file cannot be read"):
        coordinator_io.ProcessWorkerSpawner().stop(tmp_path, None, pid=0, identity=None)


def test_fence_worker_launch_claims_the_run_id_once_and_for_good(tmp_path):
    """The fence is the composer's own claim: a later launch of the run id
    refuses it, and a second fence still reads fenced. A run dir a launch
    claimed first is not fenced."""
    from bmad_loop import runsetup

    run_dir = tmp_path / "runs" / _WORKER

    assert coordinator_io.fence_worker_launch(run_dir)
    assert (run_dir / coordinator_io.WORKER_LAUNCH_FENCE).is_file()
    with pytest.raises(SystemExit, match="already exists"):
        runsetup._claim_run_dir(run_dir)
    assert coordinator_io.fence_worker_launch(run_dir)

    claimed = tmp_path / "runs" / "20990101-000002-f00d"
    runsetup._claim_run_dir(claimed)
    assert not coordinator_io.fence_worker_launch(claimed)
    assert not (claimed / coordinator_io.WORKER_LAUNCH_FENCE).exists()


def test_stop_fences_an_unrecorded_launch(tmp_path, monkeypatch):
    """A record with no pid and no composed run (its launch was interrupted
    before the pid was saved): the stop fences the run id, so that launch can
    never compose it, and only then answers ``already-finished``. A run dir
    the launch already claimed is refused while it is not composed, and stopped
    as any run once it is.
    Ablation (performed): drop the `_stop_unrecorded_launch` branch — no fence
    is written, the claimed-run case answers ``already-finished``, and this FAILS."""
    calls: list[Path] = []
    monkeypatch.setattr(runs, "stop_run", lambda run_dir: calls.append(run_dir) or True)
    spawner = coordinator_io.ProcessWorkerSpawner()
    run_dir = tmp_path / _WORKER

    assert spawner.stop(run_dir, None, pid=0, identity=None) == "already-finished"
    assert (run_dir / coordinator_io.WORKER_LAUNCH_FENCE).is_file()

    claimed = tmp_path / "20990101-000002-f00d"
    claimed.mkdir()
    with pytest.raises(runs.StopRunError, match="may still be starting"):
        spawner.stop(claimed, None, pid=0, identity=None)
    (claimed / "state.json").write_text("{}", encoding="utf-8")
    assert spawner.stop(claimed, None, pid=0, identity=None) == "stopped"
    assert calls == [claimed]


def test_stop_worker_runs_hands_each_stop_its_handle_and_record(tmp_path):
    """`stop_worker_runs` passes each worker's launch handle (when held) and its
    record's pid and spawn identity, marks a stopped one ``stopped`` and leaves a
    failed one as it was, still stopping the rest."""
    calls: list[tuple[str, coordinator_io.WorkerHandle | None, int, float | None]] = []

    class Spawner:
        def stop(self, run_dir, handle, *, pid, identity):
            calls.append((run_dir.name, handle, pid, identity))
            if run_dir.name == "r1":
                raise runs.StopRunError("wedged")
            return "stopped"

    state = RunState(run_id=_PARENT, project=str(tmp_path), started_at="now")
    state.workers = {
        "1.1": {"run_id": "r1", "slot": 1, "pid": 11, "state": "running", "pid_identity": 1.5},
        "1.2": {"run_id": "r2", "slot": 2, "pid": 22, "state": "running"},
    }
    handle = coordinator_io.WorkerHandle("r2", 22)

    out = coordinator_io.stop_worker_runs(
        tmp_path,
        state,
        spawner=Spawner(),  # type: ignore[arg-type]
        handles={"1.2": handle},
    )

    assert calls == [("r1", None, 11, 1.5), ("r2", handle, 22, None)]
    assert out == [("1.1", "r1", "error", "wedged"), ("1.2", "r2", "stopped", None)]
    assert state.workers["1.1"]["state"] == "running"
    assert state.workers["1.2"]["state"] == "stopped"


def test_stop_worker_runs_reports_a_malformed_worker_state_and_stops_the_rest(
    tmp_path, monkeypatch
):
    """Worker A's engine is live but its ``state.json`` lacks ``started_at``:
    `runs.stop_run` raises KeyError decoding it, before it requests anything.
    A is reported ``error`` (left ``running``) and B is still stopped.
    Ablation (performed): drop the state-decoding arm of `stop_worker_runs` —
    the KeyError aborts the fan-out before B and this FAILS."""
    real_stop_run = runs.stop_run
    a_dir, b_dir = runs.run_dir_for(tmp_path, "r1"), runs.run_dir_for(tmp_path, "r2")
    for run_dir in (a_dir, b_dir):
        save_state(run_dir, RunState(run_id=run_dir.name, project=str(tmp_path), started_at="x"))
    raw = json.loads((a_dir / "state.json").read_text(encoding="utf-8"))
    del raw["started_at"]
    (a_dir / "state.json").write_text(json.dumps(raw), encoding="utf-8")
    stopped: list[str] = []

    def stop_run(run_dir: Path) -> bool:
        if run_dir == a_dir:
            return real_stop_run(run_dir)
        stopped.append(run_dir.name)
        return True

    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "alive")
    monkeypatch.setattr(runs, "stop_run", stop_run)
    state = RunState(run_id=_PARENT, project=str(tmp_path), started_at="now")
    state.workers = {
        "1.1": {"run_id": "r1", "slot": 1, "pid": 11, "state": "running"},
        "1.2": {"run_id": "r2", "slot": 2, "pid": 22, "state": "running"},
    }

    out = coordinator_io.stop_worker_runs(
        tmp_path, state, spawner=coordinator_io.ProcessWorkerSpawner()
    )

    assert [(k, r, o) for k, r, o, _ in out] == [("1.1", "r1", "error"), ("1.2", "r2", "stopped")]
    assert "its run state cannot be read (KeyError" in (out[0][3] or "")
    assert stopped == ["r2"]
    assert state.workers["1.1"]["state"] == "running"
    assert state.workers["1.2"]["state"] == "stopped"


class _FakeHost:
    """Records signals; ``alive`` reads True until a force-kill lands."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.reaped = 0  # reaps after the terminate

    def terminate(self, pid: int) -> None:
        self.calls.append("terminate")

    def force_kill(self, pid: int) -> None:
        self.calls.append("force_kill")

    def reap_exited_child(self, pid: int) -> bool:
        # Counts the reaps; ``alive`` decides what they did. Reports nothing
        # collected, so `_stop_launched` always consults ``alive``.
        if "terminate" in self.calls:
            self.reaped += 1
        return False


def test_stop_launched_collects_a_worker_that_exited_as_this_processs_zombie(monkeypatch):
    """A launched worker that honors the terminate but is this process's child
    with nobody polling it stays a zombie its liveness probe reads alive until
    it is collected: the stop collects it before each read, so it reads gone
    at once and is never force-killed.
    Ablation (performed): poll ``alive`` without the reap in `_stop_launched`
    — the zombie reads alive past the grace window, is force-killed, and the
    stop raises."""
    host = _FakeHost()
    monkeypatch.setattr("bmad_loop.process_host.get_process_host", lambda: host)
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 0.05)

    def alive() -> bool:  # exited on the terminate, alive until reaped
        return not host.reaped

    coordinator_io._stop_launched(4242, alive=alive, ours=lambda: True)
    assert "force_kill" not in host.calls


def test_stop_launched_never_probes_or_kills_a_worker_its_reap_collected(monkeypatch):
    """A reap that reports it collected the exited worker means its pid is free
    for the kernel to reuse: `_stop_launched` takes it as gone and neither
    probes nor force-kills that pid, even though a stranger now answering to it
    reads alive.
    Ablation (performed): ignore `reap_exited_child`'s answer in
    `_stop_launched` — the reused pid reads alive past the grace window, is
    force-killed, and this FAILS."""

    class CollectingHost(_FakeHost):
        def reap_exited_child(self, pid: int) -> bool:
            return "terminate" in self.calls  # the first look after it collects

    host = CollectingHost()
    monkeypatch.setattr("bmad_loop.process_host.get_process_host", lambda: host)
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 0.05)
    probes: list[int] = []

    def alive() -> bool:  # the reused pid: a stranger, alive
        probes.append(1)
        return True

    coordinator_io._stop_launched(4242, alive=alive, ours=lambda: True)
    assert host.calls == ["terminate"]
    assert probes == []


@pytest.mark.parametrize("ours", [True, False])
def test_stop_launched_force_kills_a_wedged_worker_only_while_proven_ours(monkeypatch, ours):
    """A launched worker ignoring the terminate is force-killed past the grace
    window only while it is still proven the launched process; otherwise the
    stop refuses (`StopRunError`) and sends no force-kill.
    Ablation (performed): drop the `ours()` check in `_stop_launched` — the
    unproven row force-kills and this FAILS."""
    host = _FakeHost()
    monkeypatch.setattr("bmad_loop.process_host.get_process_host", lambda: host)
    monkeypatch.setattr(coordinator_io, "WORKER_STOP_WAIT_S", 0.05)

    def alive() -> bool:
        return "force_kill" not in host.calls

    if ours:
        coordinator_io._stop_launched(4242, alive=alive, ours=lambda: True)
        assert host.calls == ["terminate", "force_kill"]
    else:
        with pytest.raises(runs.StopRunError, match="not force-killed"):
            coordinator_io._stop_launched(4242, alive=alive, ours=lambda: False)
        assert host.calls == ["terminate"]
