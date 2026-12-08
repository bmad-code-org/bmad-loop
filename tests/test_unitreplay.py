"""`unitreplay.mint_replay_run` (DW-525): the transaction that mints a replay run for a
finished run's kept DEFERRED worktree unit. The CLI flow and the replay engine run end
to end in `tests/test_engine_worktree.py` (`resolve <finished-run> --reverify`); this
file pins the mint itself — what it publishes, the mount lease it takes on the run
that holds the kept worktree, and that a failure unwinds the lease and the claim."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_engine_worktree import _finished_kept_unit, _state_bytes

from bmad_loop import runs, unitreplay, verify
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
from bmad_loop.platform_util import root_identity_record

_KEY = "1-1-a"


def _mint(project, engine, **kwargs):
    task = load_state(engine.run_dir).tasks[_KEY]
    params = dict(
        project=project.project,
        paths=project,
        policy=engine.policy,
        finished_run_dir=engine.run_dir,
        story_key=_KEY,
        expected_generation=task.generation,
        trusted_config_digest="pin",
    )
    params.update(kwargs)
    return unitreplay.mint_replay_run(**params)


def _run_dirs(engine) -> list[Path]:
    return sorted(p for p in engine.run_dir.parent.iterdir() if p != engine.run_dir)


def _lease(engine, replay_dir) -> Path:
    return engine.run_dir / runs.MOUNT_LEASES_DIR / replay_dir.name


def test_mint_publishes_a_latched_replay_run_and_leaves_the_finished_run_alone(project, tmp_path):
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    old = load_state(engine.run_dir).tasks[_KEY]
    src = Path(old.worktree_path)

    replay_dir = _mint(project, engine)

    # the finished run: state.json byte-identical, one handoff pointer appended
    assert _state_bytes(engine.run_dir) == finished_before
    handoff = Journal(engine.run_dir).entries()[-1]
    assert handoff["kind"] == "unit-replay-handoff"
    assert handoff["replay_run"] == replay_dir.name and handoff["from_worktree"] == str(src)
    assert handoff["worktree"] == str(src)
    # the worktree is borrowed in place, leased from the run that holds it
    replay = load_state(replay_dir)
    task = replay.tasks[_KEY]
    assert Path(task.worktree_path) == src and src.is_dir()
    assert verify.worktree_is_registered(project.repo_root, src)
    assert verify.current_branch(src) == old.branch == task.branch
    assert task.worktree_identity == root_identity_record(src)
    assert not (replay_dir / "worktrees").exists()
    lease = json.loads(_lease(engine, replay_dir).read_text(encoding="utf-8"))
    assert lease == {
        "replay_run": replay_dir.name,
        "replay_of": engine.run_dir.name,
        "story_key": _KEY,
        "worktree": str(src),
    }
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]
    # the seeded task, latched exactly as the paused re-arm latches it
    assert task.phase == Phase.DEV_VERIFY and task.reverify_from == "deferred"
    assert task.defer_reason is None and task.generation == old.generation + 1
    assert task.baseline_commit == old.baseline_commit
    record = task.sessions[-1]
    assert record.result_json is not None
    assert Path(record.result_json["spec_file"]).is_relative_to(src)
    assert Path(record.result_json["spec_file"]).is_file()
    # the replay run: its own record, scoped to the one unit, resumable
    assert replay.replay_of == engine.run_dir.name and replay.run_type == "story"
    assert replay.story_filter == _KEY and replay.max_stories == 1
    assert replay.target_branch == load_state(engine.run_dir).target_branch
    assert list(replay.tasks) == [_KEY]
    assert not replay.finished and not replay.paused
    [start] = Journal(replay_dir).entries()
    assert start["kind"] == "unit-replay-start"
    assert start["replay_of"] == engine.run_dir.name and start["story_key"] == _KEY
    assert start["from_worktree"] == str(src) and start["worktree"] == str(src)
    assert start["branch"] == old.branch and start["baseline"] == old.baseline_commit


def test_mint_replays_a_submodule_kept_unit_in_place(project, tmp_path):
    """A kept unit whose build initialized a submodule is a tree git refuses to
    `git worktree move` at any force level. The mint never moves it: the replay
    task names the origin's tree, still registered on its branch, its submodule
    intact, a lease in the origin names the replay run, and the origin's
    state.json is byte-identical.

    Ablation (performed): restore the move into ``<replay>/worktrees/`` (a `git
    worktree move` through `verify._run_git`) — git refuses ("working trees
    containing submodules cannot be moved"), the mint raises and this FAILS."""
    from test_coordinator_io import _add_submodule

    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    old = load_state(engine.run_dir).tasks[_KEY]
    src = Path(old.worktree_path)
    checkout = _add_submodule(src, tmp_path)
    assert finished_before == _state_bytes(engine.run_dir)

    replay_dir = _mint(project, engine)

    task = load_state(replay_dir).tasks[_KEY]
    assert Path(task.worktree_path) == src
    assert verify.worktree_is_registered(project.repo_root, src)
    assert verify.current_branch(src) == old.branch
    status = subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "-C", str(src), "submodule", "status"],
        capture_output=True,
        text=True,
    )
    assert status.returncode == 0 and "vendor/sub" in status.stdout
    assert (checkout / "README").is_file()
    assert _lease(engine, replay_dir).is_file()
    assert _state_bytes(engine.run_dir) == finished_before


def test_failed_mint_leaves_no_lease(project, tmp_path, monkeypatch):
    """A failure after the lease is written (here: the replay run's state write)
    unlinks the lease this mint wrote and removes the claimed run dir; the
    worktree was never touched, and the finished run is as it was.

    Ablation (performed): skip the lease unlink in `mint_replay_run`'s except arm —
    the lease file outlives the failed mint and this FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    journal_before = Journal(engine.run_dir).entries()
    src = Path(load_state(engine.run_dir).tasks[_KEY].worktree_path)
    listing_before = sorted(p.name for p in src.iterdir())
    leased: list[Path] = []
    real_write = runs.write_mount_lease

    def write(*args, **kwargs):
        leased.append(real_write(*args, **kwargs))
        return leased[-1]

    def broken_save(_run_dir, _state):
        raise OSError("disk full")

    monkeypatch.setattr(runs, "write_mount_lease", write)
    monkeypatch.setattr(unitreplay, "save_state", broken_save)

    with pytest.raises(OSError, match="disk full"):
        _mint(project, engine)

    [lease] = leased
    assert not lease.exists()
    assert runs.read_mount_leases(engine.run_dir) == []
    assert src.is_dir() and verify.worktree_is_registered(project.repo_root, src)
    assert sorted(p.name for p in src.iterdir()) == listing_before
    assert verify.current_branch(src) == load_state(engine.run_dir).tasks[_KEY].branch
    assert _run_dirs(engine) == []
    assert _state_bytes(engine.run_dir) == finished_before
    assert Journal(engine.run_dir).entries() == journal_before


def test_failed_mint_keeps_the_lease_while_its_run_dir_survives_the_unwind(
    project, tmp_path, monkeypatch
):
    """A failure after the replay run is published (here: the finished run's
    hand-off row) unwinds the run dir — but the unwind refuses a run another
    process has started driving, and that run still works in the lender's tree.
    So the lease is unlinked only once the run dir is gone: a lease whose run
    survived keeps the lender held.

    Ablation (performed): unlink the lease before the unwind (the order this
    replaced) — the surviving run loses its lease and this FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)

    def broken_handoff(*_args, **_kwargs):
        raise OSError("journal unwritable")

    monkeypatch.setattr(unitreplay, "_journal_handoff", broken_handoff)
    monkeypatch.setattr(unitreplay.runsetup, "_unwind_composition", lambda *_a, **_k: None)

    with pytest.raises(OSError, match="journal unwritable"):
        _mint(project, engine)

    [survivor] = _run_dirs(engine)
    assert _lease(engine, survivor).is_file()
    assert runs.lease_borrowers(engine.run_dir) == [survivor.name]


@pytest.mark.parametrize("linked", ["lender", "worktrees"])
def test_leased_mount_root_refuses_a_linked_lender_or_worktrees_dir(tmp_path, linked):
    """A lender dir or ``worktrees/`` dir that is a symlink (a junction on Windows
    reads the same through `platform_util.is_link_like`) is no leased root, as in
    `WorktreeFlow.mount_confinement_root`: the abandon's rmtree fallback resolves
    its root, so a linked one would confine it to wherever the link points. The
    same layout with real dirs is still named.

    Ablations (performed), each failing its case: drop the lender
    ``is_link_like`` check (``lender``); drop the ``worktrees/`` one
    (``worktrees``)."""
    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / "20261207-000000-aaaa"
    lender_name = "20261207-010203-beef"

    def lay_out(root: Path) -> None:
        (root / "worktrees" / "1-1").mkdir(parents=True, exist_ok=True)
        (root / runs.MOUNT_LEASES_DIR).mkdir(exist_ok=True)
        (root / runs.MOUNT_LEASES_DIR / run_dir.name).write_text("{}", encoding="utf-8")

    real = runs_dir / "20261207-020304-cafe"
    lay_out(real)
    run_dir.mkdir()
    assert unitreplay._leased_mount_root(run_dir, real / "worktrees" / "1-1") == (
        real / "worktrees"
    )
    elsewhere = tmp_path / "elsewhere"
    lay_out(elsewhere)
    lender = runs_dir / lender_name
    try:
        if linked == "lender":
            lender.symlink_to(elsewhere, target_is_directory=True)
        else:
            lender.mkdir()
            (lender / runs.MOUNT_LEASES_DIR).mkdir()
            (lender / runs.MOUNT_LEASES_DIR / run_dir.name).write_text("{}", encoding="utf-8")
            (lender / "worktrees").symlink_to(elsewhere / "worktrees", target_is_directory=True)
    except OSError as e:
        pytest.skip(f"cannot create a symlink here: {e}")

    assert unitreplay._leased_mount_root(run_dir, lender / "worktrees" / "1-1") is None


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_mint_refuses_when_the_mount_vanishes_after_the_lease(
    project, tmp_path, monkeypatch, change
):
    """A removal that ran before the lease (a reclaim, or one by hand) leaves no
    tree to lend: the mount is re-proved after the lease lands. A tree
    removed, or replaced by a plain directory, then refuses, and the lease and the
    claimed run dir are unwound.

    Ablation (performed): drop the `_reprove_mount` call — the mint publishes a
    replay run over the vanished tree and `pytest.raises` FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    src = Path(load_state(engine.run_dir).tasks[_KEY].worktree_path)
    real_write = runs.write_mount_lease

    def write(*args, **kwargs):
        path = real_write(*args, **kwargs)
        if change == "removed":
            verify.worktree_remove(project.repo_root, src, force=True)
        else:
            src.rename(tmp_path / "aside")
            src.mkdir()
        return path

    monkeypatch.setattr(runs, "write_mount_lease", write)

    with pytest.raises(unitreplay.ReplayError, match="is gone|not a registered worktree"):
        _mint(project, engine)

    assert runs.read_mount_leases(engine.run_dir) == []
    assert _run_dirs(engine) == []
    assert _state_bytes(engine.run_dir) == finished_before


def _strip_handoff_rows(run_dir: Path) -> None:
    """Drop the `unit-replay-handoff` rows from ``run_dir``'s journal: the window
    between a mint's lease and its hand-off row, as a rival mint sees it."""
    path = run_dir / "journal.jsonl"
    rows = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [r for r in rows if json.loads(r).get("kind") != "unit-replay-handoff"]
    assert len(kept) == len(rows) - 1
    path.write_text("".join(kept), encoding="utf-8")


def test_mint_refuses_a_rival_on_the_lease_before_the_handoff_row(project, tmp_path):
    """The journal hand-off is appended after the finished run's lock is released,
    so it cannot close the rival-mint window alone: the lease scan under the lender's lock
    refuses a second replay of the unit while the first's run dir exists, naming
    it, and mints nothing.

    Ablation (performed): drop the `_refuse_leased_rival` call — the second mint
    publishes a second replay over the same tree and `pytest.raises` FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    first = _mint(project, engine)
    _strip_handoff_rows(engine.run_dir)

    with pytest.raises(unitreplay.ReplayError, match=f"handed to replay run {first.name}"):
        _mint(project, engine)

    assert _run_dirs(engine) == [first]
    assert runs.lease_borrowers(engine.run_dir) == [first.name]


def test_mint_refuses_an_unreadable_lease_whose_run_exists(project, tmp_path):
    """A lease that cannot be read cannot be ruled out as a rival: while the run it
    is named for exists, the mint refuses, naming the lease file.

    Ablation (performed): skip unreadable leases in `_refuse_leased_rival` — the
    mint succeeds and `pytest.raises` FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    first = _mint(project, engine)
    _strip_handoff_rows(engine.run_dir)
    _lease(engine, first).write_text("{not json", encoding="utf-8")

    with pytest.raises(unitreplay.ReplayError, match="cannot be read"):
        _mint(project, engine)

    assert _run_dirs(engine) == [first]


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "unreadable"])
def test_mint_ignores_a_lease_whose_borrower_is_gone(project, tmp_path, readable):
    """A lease whose replay run dir is absent (a mint unwound after its unlink
    failed, or a deleted replay) and no hand-off row: the borrower released it,
    and the mint succeeds."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    gone = "20261201-000000-dead"
    src = load_state(engine.run_dir).tasks[_KEY].worktree_path
    stale = runs.write_mount_lease(
        engine.run_dir, replay_run=gone, replay_of=engine.run_dir.name, story_key=_KEY, worktree=src
    )
    if not readable:
        stale.write_text("", encoding="utf-8")

    replay_dir = _mint(project, engine)

    assert _run_dirs(engine) == [replay_dir]
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]


@pytest.mark.parametrize("borrower", ["stateless", "unfinished", "finished"])
def test_mint_checks_a_lease_of_the_same_unit_from_another_source(project, tmp_path, borrower):
    """A lease of this unit whose source is another run (a chained replay borrowed
    the same tree through a replay of this run) blocks while its borrower still
    needs the tree — unfinished, or a stateless dir whose refusal names the
    by-hand remedy (no run command reaches it) — and not once it has finished.

    Ablation (performed): skip every lease whose ``replay_of`` differs in
    `_refuse_leased_rival` — the ``stateless`` and ``unfinished`` cases mint and
    FAIL."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    src = load_state(engine.run_dir).tasks[_KEY].worktree_path
    chained_of, chained = "20261201-000000-a1a1", "20261201-000001-b2b2"
    runs.write_mount_lease(
        engine.run_dir, replay_run=chained, replay_of=chained_of, story_key=_KEY, worktree=src
    )
    chained_dir = engine.run_dir.parent / chained
    chained_dir.mkdir()
    if borrower != "stateless":
        save_state(
            chained_dir,
            RunState(
                run_id=chained,
                project=str(project.project),
                started_at="2026-12-01T00:00:01",
                replay_of=chained_of,
                finished=borrower == "finished",
                run_dir_identity=root_identity_record(chained_dir),
            ),
        )

    if borrower == "finished":
        replay_dir = _mint(project, engine)
        assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]
        return
    with pytest.raises(unitreplay.ReplayError, match=f"handed to replay run {chained}") as e:
        _mint(project, engine)
    if borrower == "stateless":
        assert f"remove {chained_dir} by hand" in str(e.value)
    else:
        assert f"bmad-loop status {chained}" in str(e.value)
    assert _run_dirs(engine) == [chained_dir]


def test_mint_refuses_a_kept_worktree_outside_a_runs_worktrees_dir(project, tmp_path):
    """The lender is found from the mount path: a kept tree that is not directly in
    a run's ``worktrees/`` under this project's runs dir has no run to lease it
    from, so the mint refuses before claiming anything.

    Ablation (performed): return ``src.parent.parent`` from `_physical_lender`
    unchecked — a lease dir is created beside the tree, the mint succeeds and
    `pytest.raises` FAILS."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    state = load_state(engine.run_dir)
    src = Path(state.tasks[_KEY].worktree_path)
    elsewhere = tmp_path / "outside" / "worktrees" / _KEY
    elsewhere.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(project.project), "worktree", "move", str(src), str(elsewhere)],
        check=True,
        capture_output=True,
    )
    state.tasks[_KEY].worktree_path = str(elsewhere)
    save_state(engine.run_dir, state)
    finished_before = _state_bytes(engine.run_dir)

    with pytest.raises(unitreplay.ReplayError, match="not directly under a run's worktrees"):
        _mint(project, engine)

    assert _run_dirs(engine) == []
    assert not (elsewhere.parent.parent / runs.MOUNT_LEASES_DIR).exists()
    assert _state_bytes(engine.run_dir) == finished_before


def test_mint_locked_recheck_refuses_a_changed_story(project, tmp_path):
    """The lock-free CLI checks saw one generation; a different one under the lock
    refuses before anything is claimed or leased."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    task = load_state(engine.run_dir).tasks[_KEY]

    with pytest.raises(unitreplay.ReplayError, match="changed while resolve"):
        _mint(project, engine, expected_generation=task.generation + 1)

    assert Path(task.worktree_path).is_dir()
    assert _run_dirs(engine) == []
    assert runs.read_mount_leases(engine.run_dir) == []
    assert _state_bytes(engine.run_dir) == finished_before


@pytest.mark.parametrize("live", ["alive", "unknown"])
def test_mint_locked_recheck_refuses_a_live_engine(project, tmp_path, monkeypatch, live):
    """Under the lock a provably-live engine refuses, and an unverifiable one does
    without `force` — before anything is claimed or leased."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    src = Path(load_state(engine.run_dir).tasks[_KEY].worktree_path)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: live)

    with pytest.raises(unitreplay.ReplayError, match="still live|unverifiable pid"):
        _mint(project, engine, force=False)

    assert src.is_dir() and _run_dirs(engine) == []
    assert runs.read_mount_leases(engine.run_dir) == []
    assert _state_bytes(engine.run_dir) == finished_before


def test_mint_force_admits_an_unknown_liveness(project, tmp_path, monkeypatch):
    engine, _marker = _finished_kept_unit(project, tmp_path)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "unknown")

    replay_dir = _mint(project, engine, force=True)

    assert _run_dirs(engine) == [replay_dir]
    assert load_state(replay_dir).replay_of == engine.run_dir.name


def test_mint_locked_recheck_catches_a_refusal_arising_after_the_callers_checks(project, tmp_path):
    """The worktree vanished between the caller's lock-free checks and the mint: the
    refusal is re-run under the lock and nothing is claimed."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    src = Path(load_state(engine.run_dir).tasks[_KEY].worktree_path)
    verify.worktree_remove(project.repo_root, src, force=True)

    with pytest.raises(unitreplay.ReplayError, match="is gone"):
        _mint(project, engine)

    assert _run_dirs(engine) == []
    assert _state_bytes(engine.run_dir) == finished_before


def test_mint_rehomes_an_absolute_restore_patch_onto_the_live_worktree(project, tmp_path):
    """After a project move a latched intent-gap patch spelled absolutely inside the
    launch-time tree is re-homed onto the live tree the replay borrows, as the spec
    paths are — the engine re-applies it after every reset.

    Ablation (performed): drop the `restore_patch` rehome in
    `unitreplay._replay_state` and the seeded latch still points into the
    launch-time spelling."""
    from test_engine_worktree import _record_launch_under

    engine, _marker = _finished_kept_unit(project, tmp_path)
    live = Path(load_state(engine.run_dir).tasks[_KEY].worktree_path)
    _record_launch_under(engine.run_dir, tmp_path / "renamed-away")
    state = load_state(engine.run_dir)
    recorded = Path(state.tasks[_KEY].worktree_path)
    assert recorded != live
    state.tasks[_KEY].restore_patch = str(recorded / "intent-gap.patch")
    save_state(engine.run_dir, state)

    replay_dir = _mint(project, engine)

    task = load_state(replay_dir).tasks[_KEY]
    assert task.worktree_path == str(live)
    assert task.restore_patch == str(live / "intent-gap.patch")


# ------------------------------------------------- abandon_refusal (DW-535)


def _abandon_subject(
    *, replay_of="20261001-000000-aaaa", phase=Phase.ESCALATED, wt="/x/wt", branch="b"
):
    state = RunState(
        run_id="20261010-000000-bbbb", project="/x", started_at="t", replay_of=replay_of
    )
    task = StoryTask(story_key=_KEY, epic=1, phase=phase)
    task.worktree_path = wt
    task.branch = branch
    return state, task


def test_abandon_refusal_refuses_a_run_that_is_not_a_replay():
    state, task = _abandon_subject(replay_of="")
    refusal = unitreplay.abandon_refusal(state, task, _KEY)
    assert refusal is not None and "closes replay runs only" in refusal
    assert f"bmad-loop resolve {state.run_id}`" in refusal and "--adopt-branch" in refusal


@pytest.mark.parametrize("phase", [Phase.DEFERRED, Phase.DONE, Phase.PENDING])
def test_abandon_refusal_refuses_a_task_that_is_not_escalated(phase):
    state, task = _abandon_subject(phase=phase)
    refusal = unitreplay.abandon_refusal(state, task, _KEY)
    assert refusal is not None and "is not escalated" in refusal


@pytest.mark.parametrize(
    ("wt", "branch"), [("", "b"), ("/x/wt", "")], ids=["no-worktree", "no-branch"]
)
def test_abandon_refusal_refuses_a_task_without_a_kept_unit(wt, branch):
    state, task = _abandon_subject(wt=wt, branch=branch)
    refusal = unitreplay.abandon_refusal(state, task, _KEY)
    assert refusal is not None and "no kept worktree unit" in refusal


def test_abandon_refusal_admits_an_escalated_replay_unit():
    state, task = _abandon_subject()
    assert unitreplay.abandon_refusal(state, task, _KEY) is None


@pytest.mark.parametrize("recorded", [True, False])
def test_handoff_journal_is_pinned_to_the_finished_run_state(tmp_path, recorded):
    """The one row the finished run gets goes through a journal pinned to the
    finished run's own state: no notice when that state carries its run-dir record,
    one `journal-unpinned` notice ahead of the handoff when it predates the record.

    Ablation: build the handoff journal bare and the record-less row loses its
    notice."""
    run_dir = tmp_path / "finished"
    run_dir.mkdir()
    finished = RunState(
        run_id="finished",
        project=str(tmp_path),
        started_at="now",
        run_dir_identity=root_identity_record(run_dir) if recorded else None,
    )

    unitreplay._journal_handoff(
        run_dir, finished, _KEY, replay_run="replay", src=tmp_path / "a", dst=tmp_path / "b"
    )

    kinds = [e["kind"] for e in Journal(run_dir).entries()]
    if recorded:
        assert kinds == ["unit-replay-handoff"]
    else:
        assert kinds == ["journal-unpinned", "unit-replay-handoff"]


def test_replay_task_worked_time_recorded(project, tmp_path, monkeypatch):
    """A replay run's seeded task carries the finished run's worked time (a copy of
    its task), and `Engine._finish_inflight` opens its clock for the reverify arm
    WITHOUT a restart: the replay's own time adds to both figures, and the DONE
    save closes it. ABLATION: drop the `_work_clock_open` at the top of the base
    `_finish_inflight` per-task body and the replay adds nothing."""
    from conftest import _WallClock, assert_work_clock_invariants
    from test_engine_worktree import _mock_adapters, _replay_dirs, _resolve_finished

    monkeypatch.setattr("bmad_loop.engine._wall_now", _WallClock(step=1.0))
    engine, marker = _finished_kept_unit(project, tmp_path)
    source = load_state(engine.run_dir).tasks[_KEY]
    assert source.worked_s is not None and source.worked_s > 0
    assert source.restart_worked_s is not None and source.worked_since is None
    marker.write_text("up\n")
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", _KEY, "--resume") == 0

    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    task = replay.tasks[_KEY]
    assert task.phase == Phase.DONE and task.worked_since is None
    assert task.worked_s is not None and task.restart_worked_s is not None
    gained = task.worked_s - source.worked_s
    assert gained > 0
    assert task.restart_worked_s - source.restart_worked_s == gained  # no restart
    assert_work_clock_invariants(replay)
