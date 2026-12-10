"""`workerrun`: the child WORKER run contract for parallel ticket fan-out, and the
hidden ``bmad-loop run --worker-of/--worker-unit/--worker-base`` launch that mints
one. The pure half (the outcome file, the coordinator refusal, the sha shape) is
pinned directly; the launch is driven through `cli.main` on the sandbox project
with a recording engine, so no session is spawned. What the worker engine does
once composed is `tests/test_tickets_engine.py`'s."""

from __future__ import annotations

import dataclasses
import json

import pytest
from conftest import (
    DEFAULT_TREE,
    V7_DEFAULT_INITIATIVE,
    grant_plugin,
    install_bmad_v7,
    install_build_auto_v7_skill,
    write_ticket_tree,
)
from test_cli import TICKETS_POLICY, _make_validate_pass, _StubEngine

from bmad_loop import cli, envvars, platform_util
from bmad_loop import policy as policy_mod
from bmad_loop import runs, verify, workerrun
from bmad_loop.cli import ExitCode
from bmad_loop.journal import load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
from bmad_loop.plugins.grants import grants_digest
from bmad_loop.plugins.store import load_grants

_COORD = "20990101-000000-c0de"
_WORKER = "20990101-000001-beef"
_UNIT = "1.1"
_WORKER_POLICY = TICKETS_POLICY + '\n[scm]\nisolation = "worktree"\n'


_TOPO: dict = {"tier": "T2", "store_repo": None}
_V7_SWEEP: dict = {"run_type": "sweep", "initiative": "init-a", "store_topology": _TOPO}


def _coord_state(**kw) -> RunState:
    """A coordinator that can coordinate: a tickets story run with a target."""
    fields: dict = dict(
        run_id=_COORD, project="/p", started_at="x", source="tickets", target_branch="main"
    )
    fields.update(kw)
    return RunState(**fields)


# ------------------------------------------------------------------ outcome file


def test_outcome_round_trips_and_is_atomic(tmp_path):
    """What `write_worker_outcome` publishes, `read_worker_outcome` reads back
    whole, and the atomic write leaves nothing beside the file."""
    payload = workerrun.build_worker_outcome(
        _coord_state(run_id=_WORKER, worker_of=_COORD, story_filter=_UNIT, finished=True)
    )

    workerrun.write_worker_outcome(tmp_path, payload)

    assert workerrun.read_worker_outcome(tmp_path) == payload
    assert sorted(p.name for p in tmp_path.iterdir()) == [workerrun.WORKER_OUTCOME_FILE]


def test_read_outcome_absent_is_none_malformed_raises(tmp_path):
    """None means ONLY "no file yet": every malformed document raises, so a fault
    never reads as an outcome still pending.

    Ablation (performed): drop the `schema_version` check in `read_worker_outcome`
    -> the version-2 document was returned and `pytest.raises` FAILED (DID NOT
    RAISE); drop the `isinstance(payload, dict)` check -> the list row raised
    AttributeError, not WorkerOutcomeError, and FAILED; narrow the
    `except ValueError` around `json.loads` -> the `{` row raised a bare
    JSONDecodeError and FAILED."""
    assert workerrun.read_worker_outcome(tmp_path) is None

    path = tmp_path / workerrun.WORKER_OUTCOME_FILE
    for text in (
        "{",
        json.dumps({"schema_version": 2}),
        json.dumps([{"schema_version": workerrun.WORKER_OUTCOME_SCHEMA_VERSION}]),
    ):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(workerrun.WorkerOutcomeError):
            workerrun.read_worker_outcome(tmp_path)


def test_read_outcome_that_cannot_be_read_raises_an_outcome_error(tmp_path):
    """A ``worker-outcome.json`` that exists but cannot be read — a directory at
    the path, bytes that are not UTF-8 — raises `WorkerOutcomeError`, the one
    error the coordinator faults a single worker on, never a bare OSError that
    would crash it out of its poll.

    Ablation (performed): drop the `except (OSError, UnicodeDecodeError)` arm
    in `read_worker_outcome` -> the directory row raised IsADirectoryError and
    FAILED."""
    path = tmp_path / workerrun.WORKER_OUTCOME_FILE
    path.mkdir()
    with pytest.raises(workerrun.WorkerOutcomeError, match="unreadable worker outcome"):
        workerrun.read_worker_outcome(tmp_path)

    path.rmdir()
    path.write_bytes(b"\xff\xfe{")
    with pytest.raises(workerrun.WorkerOutcomeError, match="UnicodeDecodeError"):
        workerrun.read_worker_outcome(tmp_path)


def test_build_outcome_with_a_registered_task():
    """A registered unit's phase, commit, branch and worktree ride the outcome,
    with the worker's pins."""
    task = StoryTask(
        story_key=_UNIT,
        epic=1,
        phase=Phase.BUILT,
        commit_sha="a" * 40,
        branch="bmad-loop/1.1",
        worktree_path="/runs/w/worktrees/1.1",
    )
    state = _coord_state(
        run_id=_WORKER,
        worker_of=_COORD,
        worker_slot=2,
        worker_slots=3,
        worker_base="b" * 40,
        story_filter=_UNIT,
        finished=True,
        tasks={_UNIT: task},
    )

    out = workerrun.build_worker_outcome(state)

    assert out["schema_version"] == workerrun.WORKER_OUTCOME_SCHEMA_VERSION
    assert (out["run_id"], out["worker_of"], out["unit"]) == (_WORKER, _COORD, _UNIT)
    assert (out["slot"], out["slots"], out["dispatch_base"]) == (2, 3, "b" * 40)
    assert out["phase"] == "built"
    assert out["commit_sha"] == "a" * 40
    assert out["branch"] == "bmad-loop/1.1"
    assert out["worktree_path"] == "/runs/w/worktrees/1.1"
    assert out["finished"] is True and out["pause"] is None


def test_build_outcome_with_no_task():
    """A worker that never registered its unit reports no phase, not a guess."""
    out = workerrun.build_worker_outcome(
        _coord_state(run_id=_WORKER, worker_of=_COORD, story_filter=_UNIT, crashed=True)
    )

    assert out["phase"] is None
    assert out["commit_sha"] is None and out["branch"] is None
    assert out["worktree_path"] is None and out["defer_reason"] is None
    assert out["crashed"] is True


def test_build_outcome_with_a_pause():
    """A paused worker carries the whole pause record for its coordinator."""
    state = _coord_state(
        run_id=_WORKER,
        worker_of=_COORD,
        story_filter=_UNIT,
        paused_reason="usage limit",
        paused_stage="usage-limit",
        paused_story_key=_UNIT,
        paused_reset_at="2099-01-01T00:00:00+00:00",
        paused_limit_class="session",
    )

    out = workerrun.build_worker_outcome(state)

    assert out["pause"] == {
        "reason": "usage limit",
        "stage": "usage-limit",
        "story_key": _UNIT,
        "reset_at": "2099-01-01T00:00:00+00:00",
        "limit_class": "session",
    }


# ------------------------------------------------------- refusal + sha shape


@pytest.mark.parametrize(
    "change,fragment",
    [
        ({"run_type": "migrate"}, "not a story or sweep run"),
        ({"run_type": "sweep"}, "a v6 sweep cannot coordinate workers"),
        ({"run_type": "sweep", "initiative": "init-a"}, "a v6 sweep cannot coordinate workers"),
        ({"run_type": "sweep", "store_topology": _TOPO}, "a v6 sweep cannot coordinate workers"),
        ({**_V7_SWEEP, "finished": True}, "is finished"),
        ({**_V7_SWEEP, "parent_initiative": "initiative-parent"}, "chained child run"),
        ({**_V7_SWEEP, "worker_of": "20990101-000009-aaaa"}, "itself a worker"),
        ({**_V7_SWEEP, "target_branch": ""}, "no pinned target branch"),
        (_V7_SWEEP, None),
        ({"source": "sprint-status"}, "workers build tickets only"),
        ({"finished": True}, "is finished"),
        ({"worker_of": "20990101-000009-aaaa"}, "itself a worker"),
        ({"replay_of": "20990101-000009-aaaa"}, "kept-unit replay run"),
        ({"target_branch": ""}, "no pinned target branch"),
        ({"parent_initiative": "initiative-parent"}, "chained child run"),
        ({}, None),
    ],
    ids=[
        "other-run-type",
        "v6-sweep",
        "sweep-no-topology",
        "sweep-no-initiative",
        "v7-sweep-finished",
        "v7-sweep-chained",
        "v7-sweep-worker",
        "v7-sweep-no-target",
        "v7-sweep-accepted",
        "not-tickets",
        "finished",
        "worker",
        "replay",
        "no-target",
        "chained-child",
        "accepted",
    ],
)
def test_parent_refusal_cases(change, fragment):
    """Each disqualifying coordinator state refuses on its own, and a tickets
    story run or a v7 sweep (initiative and store topology recorded) with a
    target is accepted. A sweep's launch-default ``source`` is never asked.

    Ablation (performed): drop the v6-sweep refusal -> the three v6 rows returned
    None and FAILED; drop the `if parent.finished:` refusal -> `v7-sweep-finished`
    returned None and FAILED; drop the `if parent.parent_initiative:` refusal ->
    `v7-sweep-chained` returned None and FAILED.

    Ablation (performed): drop the `if parent.worker_of:` refusal -> the
    `worker` row returned None and FAILED; drop the `if not parent.target_branch:`
    refusal -> the `no-target` row returned None and FAILED; drop the
    `if parent.parent_initiative:` refusal -> the `chained-child` row returned
    None and FAILED."""
    refusal = workerrun.parent_refusal(dataclasses.replace(_coord_state(), **change))

    if fragment is None:
        assert refusal is None
    else:
        assert refusal is not None and fragment in refusal


@pytest.mark.parametrize(
    "value,ok",
    [
        ("a" * 40, True),
        ("0123456789abcdef" * 4, True),
        ("A" * 40, False),
        ("a" * 39, False),
        ("a" * 41, False),
        ("g" * 40, False),
        ("", False),
    ],
    ids=["sha1", "sha256", "uppercase", "short", "41-chars", "non-hex", "empty"],
)
def test_is_full_sha(value, ok):
    """Only a full lowercase SHA-1 or SHA-256 object name qualifies."""
    assert workerrun.is_full_sha(value) is ok


# ------------------------------------------------------------------- CLI launch


def _worker_argv(project, *, base: str | None = None, extra=()) -> list[str]:
    argv = ["run", "--project", str(project), "--run-id", _WORKER]
    argv += ["--worker-of", _COORD, "--worker-unit", _UNIT]
    if base is not None:
        argv += ["--worker-base", base]
    return [*argv, *extra]


def _set_slot(monkeypatch, slot="2", slots="3") -> None:
    monkeypatch.setenv(envvars.SLOT, slot)
    monkeypatch.setenv(envvars.SLOTS, slots)


def _save_coord(project, **kw):
    run_dir = runs.run_dir_for(project, _COORD)
    run_dir.mkdir(parents=True, exist_ok=True)
    kw.setdefault("run_dir_identity", platform_util.root_identity_record(run_dir))
    save_state(run_dir, _coord_state(project=str(project), **kw))
    return run_dir


def _run_ids(project) -> list[str]:
    root = project / runs.RUNS_DIR
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


def _worker_project(project, monkeypatch, capsys, *, coord=None):
    """A v7 tickets project under worktree isolation that validates, plus a live
    coordinator run whose trusted digest is the current config's. Returns the
    project root and the repo HEAD sha (a real dispatch base)."""

    def v7_config(sandbox):
        write_ticket_tree(install_bmad_v7(sandbox.project), DEFAULT_TREE)

    _make_validate_pass(
        project,
        monkeypatch,
        capsys,
        policy=_WORKER_POLICY,
        skills=install_build_auto_v7_skill,
        bmad_config=v7_config,
    )
    root = project.project
    pol = policy_mod.load(root / ".bmad-loop" / "policy.toml")
    digest = cli._trusted_config_digest(pol, root, profiles=cli._launch_profiles(pol, root))
    fields = dict(
        initiative=V7_DEFAULT_INITIATIVE,
        initiative_folder=str(root / "_bmad-output" / V7_DEFAULT_INITIATIVE),
        store_topology={"layout": "T1", "pinned": "by-the-coordinator"},
        trusted_config_digest=digest,
    )
    fields.update(coord or {})
    _save_coord(root, **fields)
    runs.write_trusted_config_digest(root, _COORD, digest)
    runs.write_trusted_grants_digest(root, _COORD, grants_digest(load_grants(root)))
    return root, verify.rev_parse_head(root)


def test_run_help_hides_worker_flags(capsys):
    """The worker triple is never an operator surface: `run --help` lists none.

    Ablation (performed): drop `help=argparse.SUPPRESS` from `--worker-base` ->
    `--worker-base` appeared in the help and this FAILED."""
    with pytest.raises(SystemExit):
        cli.main(["run", "--help"])
    out = capsys.readouterr().out
    assert "--max-stories" in out, "premise: this is the run help"
    for flag in ("--worker-of", "--worker-unit", "--worker-base"):
        assert flag not in out


def test_worker_refuses_without_worker_base(project, capsys, monkeypatch):
    """Half the triple is a usage error, not an ordinary run.

    Ablation (performed): delete the `if not worker_of or not unit or not base:`
    check -> the launch went on (`is_full_sha(None)` raised TypeError, caught by
    `main` as exit 1) and the USAGE assertion FAILED."""
    _set_slot(monkeypatch)

    rc = cli.main(_worker_argv(project.project))

    assert rc == ExitCode.USAGE
    assert "go together" in capsys.readouterr().err
    assert _run_ids(project.project) == []


@pytest.mark.parametrize(
    "extra",
    [["--epic", "1"], ["--story", "1.2"], ["--max-stories", "2"], ["--spec", "x"], ["--dry-run"]],
    ids=["epic", "story", "max-stories", "spec", "dry-run"],
)
def test_worker_refuses_a_clashing_selector(project, capsys, monkeypatch, extra):
    """A worker's scope is its one unit: every ordinary run selector refuses.

    Ablation (performed): delete the `if clashing:` refusal -> every row went on
    to read the absent coordinator (exit 1) and FAILED on the USAGE assertion."""
    _set_slot(monkeypatch)

    rc = cli.main(_worker_argv(project.project, base="a" * 40, extra=extra))

    assert rc == ExitCode.USAGE
    assert f"takes no {extra[0]}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad",
    [("--worker-of", "../escape"), ("--worker-base", "abc123")],
    ids=["run-id", "short-sha"],
)
def test_worker_refuses_bad_worker_of_and_base(project, capsys, monkeypatch, bad):
    """A coordinator id that is not a run id, or a base that is not a full sha,
    is a usage error before any path is touched.

    Ablation (performed): delete the `is_valid_run_id` refusal -> the run-id row
    read `runs/../escape/state.json` (exit 1, unreadable coordinator) and FAILED; delete the `is_full_sha`
    refusal -> the short-sha row exited 1 and FAILED."""
    _set_slot(monkeypatch)
    argv = _worker_argv(project.project, base="a" * 40)
    argv[argv.index(bad[0]) + 1] = bad[1]

    assert cli.main(argv) == ExitCode.USAGE
    assert f"invalid {bad[0]}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "slot,slots",
    [(None, None), ("1", None), ("0", "2"), ("3", "2"), ("x", "2")],
    ids=["unset", "one-only", "zero", "slot-over-slots", "non-int"],
)
def test_worker_refuses_bad_slot_env(project, capsys, monkeypatch, slot, slots):
    """A worker that cannot say which slot it holds does not start.

    Ablation (performed): delete the `except ValueError` refusal around
    `worker_slot_env` -> the malformed rows raised out to `main` (exit 1) and
    FAILED; delete the `if slot_pair is None:` refusal -> the unset row raised
    TypeError unpacking None (exit 1) and FAILED."""
    for name, value in ((envvars.SLOT, slot), (envvars.SLOTS, slots)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    rc = cli.main(_worker_argv(project.project, base="a" * 40))

    assert rc == ExitCode.USAGE
    assert envvars.SLOT in capsys.readouterr().err


def test_worker_refuses_non_tickets_coordinator(project, capsys, monkeypatch):
    """A coordinator that cannot coordinate refuses before any run dir is minted.

    Ablation (performed): delete the `parent_refusal` check in `_cmd_run_worker`
    -> the launch went on to the isolation refusal (still exit 1) but without the
    "workers build tickets only" line, and FAILED."""
    _set_slot(monkeypatch)
    _save_coord(project.project, source="sprint-status")

    rc = cli.main(_worker_argv(project.project, base="a" * 40))

    assert rc == ExitCode.FAILURE
    assert "workers build tickets only" in capsys.readouterr().err
    assert _run_ids(project.project) == [_COORD]


def test_worker_refuses_an_isolation_conflict(project, capsys, monkeypatch, tmp_path):
    """`isolation = "worktree"` beside a DISJOINT `repo_root` (the project is not
    inside it) refuses the worker before any run dir is minted, as it refuses
    `run` (#414).

    Ablation (performed): delete the `_reject_isolation_conflict` call in
    `_cmd_run_worker` -> the launch went on to the dispatch-base check (the
    sibling `repo_root` is a plain dir, so the base resolved to nothing, exit 1)
    without the isolation line, and FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    code = tmp_path / "sibling-code"
    code.mkdir()
    config = root / "_bmad" / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8") + f"repo_root = {json.dumps(code.as_posix())}\n",
        encoding="utf-8",
    )

    rc = cli.main(_worker_argv(root, base=head))

    assert rc != ExitCode.OK
    err = capsys.readouterr().err
    assert 'isolation = "worktree" needs the project directory to be inside repo_root' in err
    assert _run_ids(root) == [_COORD]


def test_worker_refuses_a_dispatch_base_that_is_not_a_commit(project, capsys, monkeypatch):
    """A well-formed sha that names no commit in the repo refuses.

    Ablation (performed): replace `resolved != w.base` with `False` -> the worker
    run launched (exit 0, run dir minted) and FAILED."""
    root, _head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    monkeypatch.setattr(cli, "TicketsEngine", _StubEngine)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    absent = "0" * 40

    rc = cli.main(_worker_argv(root, base=absent))

    assert rc == ExitCode.FAILURE
    assert f"dispatch base {absent} is not a commit" in capsys.readouterr().err
    assert _run_ids(root) == [_COORD]


def test_worker_refuses_config_digest_mismatch(project, capsys, monkeypatch):
    """Siblings run the config their coordinator launched under: an exec-reachable
    policy edit since then refuses the worker before its run dir is minted.

    Ablation (performed): delete the `if pinned != digest:` refusal in
    `_cmd_run_worker` -> the worker launched on the edited config (exit 0, run
    dir minted) and FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    monkeypatch.setattr(cli, "TicketsEngine", _StubEngine)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    policy = root / ".bmad-loop" / "policy.toml"
    policy.write_text(
        policy.read_text(encoding="utf-8") + '\n[verify]\ncommands = ["echo drifted"]\n',
        encoding="utf-8",
    )

    rc = cli.main(_worker_argv(root, base=head))

    assert rc == ExitCode.FAILURE
    assert "config digest mismatch" in capsys.readouterr().err
    assert _run_ids(root) == [_COORD]


@pytest.mark.parametrize("stamp", ["missing", "undecodable"])
def test_worker_refuses_an_unvouched_config_baseline(project, capsys, monkeypatch, stamp):
    """A worker launches unattended, so it never falls back to the coordinator's
    session-writable state.json digest: an absent or unreadable stamp refuses it
    before its run dir is minted, even when the state.json copy matches.

    Ablation (performed): restore the `_pinned_config_digest` fallback in
    `_cmd_run_worker` -> both rows launched (exit 0, run dir minted) and FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    monkeypatch.setattr(cli, "TicketsEngine", _StubEngine)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    path = runs.config_digest_path_for(root, _COORD)
    if stamp == "missing":
        path.unlink()
    else:
        path.write_bytes(b"\xff\xfe not utf-8")

    rc = cli.main(_worker_argv(root, base=head))

    assert rc == ExitCode.FAILURE
    err = capsys.readouterr().err
    assert "trusted host-exec config baseline could not be read" in err
    assert "stop and resume the coordinator" in err
    assert _run_ids(root) == [_COORD]


def test_worker_refuses_a_grant_added_since_the_coordinator_launched(project, capsys, monkeypatch):
    """Siblings run the plugin grants their coordinator launched with: a project
    plugin granted in the store after the coordinator stamped its set refuses the
    worker before its run dir is minted, though the grant matches the plugin's
    bytes and the trust gate alone would pass it.

    Ablation (performed): delete the `_worker_grants_refusal` check in
    `_cmd_run_worker` -> the worker launched under the new grant (exit 0, run dir
    minted) and FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    monkeypatch.setattr(cli, "TicketsEngine", _StubEngine)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    pdir = root / ".bmad-loop" / "plugins" / "late"
    pdir.mkdir(parents=True)
    (pdir / "plugin.toml").write_text(
        '[plugin]\nname = "late"\napi_version = 1\n[hooks.pre_run]\ncmd = "true"\n',
        encoding="utf-8",
    )
    grant_plugin(root, "late", store_project=root)
    assert load_grants(root).get("late") is not None, "premise: the store holds the new grant"

    rc = cli.main(_worker_argv(root, base=head))

    assert rc == ExitCode.FAILURE
    err = capsys.readouterr().err
    assert "grant digest mismatch" in err
    assert _run_ids(root) == [_COORD]


@pytest.mark.parametrize("stamp", ["missing", "undecodable"])
def test_worker_refuses_an_unvouched_grant_baseline(project, capsys, monkeypatch, stamp):
    """No grant stamp the worker can read, no worker: there is no in-tree copy to
    fall back to, so an absent or unreadable stamp refuses before the run dir is
    minted, even when the store is unchanged.

    Ablation (performed): make `_worker_grants_refusal` return None on a `None`
    stamp -> both rows launched (exit 0, run dir minted) and FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    monkeypatch.setattr(cli, "TicketsEngine", _StubEngine)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    path = runs.grants_digest_path_for(root, _COORD)
    if stamp == "missing":
        path.unlink()
    else:
        path.write_bytes(b"\xff\xfe not utf-8")

    rc = cli.main(_worker_argv(root, base=head))

    assert rc == ExitCode.FAILURE
    err = capsys.readouterr().err
    assert "launch plugin grants could not be read" in err
    assert "stop and resume the coordinator" in err
    assert _run_ids(root) == [_COORD]


def test_worker_launch_composes_a_seeded_tickets_run(project, capsys, monkeypatch):
    """A valid worker launch composes `cli.TicketsEngine` on a state seeded from
    its coordinator: the unit as the only pick scope, the slot pair from the env,
    the dispatch base, and the coordinator's target and tree pins copied verbatim
    (the store topology here is one no classification would produce). The
    coordinator owns the main checkout, so the worktree-clean check and the stale
    reconcile are skipped.

    Ablation (performed): drop `worker=True` from the `_launch_gates` call in
    `_cmd_run_worker` -> `verify.worktree_clean` and `cli._reconcile_stale` were
    both called and this FAILED."""
    root, head = _worker_project(
        project, monkeypatch, capsys, coord={"target_branch": "integration/main"}
    )
    _set_slot(monkeypatch, "2", "3")
    built: list[dict] = []

    class _Recording(_StubEngine):
        def __init__(self, **kw):
            built.append(kw)

    gate_calls: list[str] = []

    def clean(*_a, **_k):
        gate_calls.append("worktree_clean")
        return True

    monkeypatch.setattr(cli, "TicketsEngine", _Recording)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    monkeypatch.setattr(cli, "_reconcile_stale", lambda *_a, **_k: gate_calls.append("reconcile"))
    monkeypatch.setattr(verify, "worktree_clean", clean)

    assert cli.main(_worker_argv(root, base=head)) == ExitCode.OK

    assert gate_calls == []
    assert len(built) == 1
    state = load_state(runs.run_dir_for(root, _WORKER))
    assert built[0]["state"].worker_of == _COORD
    assert (state.worker_of, state.worker_slot, state.worker_slots) == (_COORD, 2, 3)
    assert state.worker_base == head
    assert (state.story_filter, state.max_stories) == (_UNIT, 1)
    assert state.source == "tickets"
    assert state.target_branch == "integration/main"
    coord = load_state(runs.run_dir_for(root, _COORD))
    assert state.initiative == coord.initiative == V7_DEFAULT_INITIATIVE
    assert state.initiative_folder == coord.initiative_folder
    assert state.parent_initiative == coord.parent_initiative
    assert state.store_topology == {"layout": "T1", "pinned": "by-the-coordinator"}
    out = capsys.readouterr().out
    assert f"worker of {_COORD}, slot 2/3" in out and "stub summary" in out


def test_worker_resume_refuses_a_non_worktree_isolation(project, capsys, monkeypatch):
    """A worker resumes only as it launched: with `[scm] isolation` edited away
    from `"worktree"` while it was down, `resume` refuses before any engine is
    composed, where `_finish_inflight`'s restart arm would otherwise drive its
    unit in the main checkout its coordinator's lane writes.

    Ablation (performed): delete the `state.worker_of` refusal in
    `_prepare_resume_locked` -> the resume composed an engine and this FAILED."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    built: list[dict] = []

    class _Recording(_StubEngine):
        def __init__(self, **kw):
            built.append(kw)

    monkeypatch.setattr(cli, "TicketsEngine", _Recording)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    assert cli.main(_worker_argv(root, base=head)) == ExitCode.OK
    assert len(built) == 1
    capsys.readouterr()
    policy = root / ".bmad-loop" / "policy.toml"
    text = policy.read_text(encoding="utf-8")
    assert 'isolation = "worktree"' in text
    policy.write_text(
        text.replace('isolation = "worktree"', 'isolation = "none"'), encoding="utf-8"
    )
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    # The sandbox coordinator pins a placeholder store topology; pass that later
    # gate so the ablation below reaches the engine.
    monkeypatch.setattr(cli, "_reject_store_topology", lambda *_a, **_k: None)

    rc = cli.main(["resume", "--project", str(root), _WORKER])

    assert rc == ExitCode.FAILURE
    err = capsys.readouterr().err
    assert f"cannot resume {_WORKER}" in err
    assert 'a worker run needs [scm] isolation = "worktree"' in err
    assert len(built) == 1


def test_worker_resume_approves_its_plan_while_its_coordinator_is_paused(
    project, capsys, monkeypatch
):
    """The approval of a worker paused at a plan checkpoint is the operator's
    own `bmad-loop resume <worker>` (the coordinator's resume never gives it):
    that resume is admitted while the coordinator sits paused at `worker-drain`,
    composes the worker's engine with its pause cleared, and leaves the
    coordinator untouched for its own resume to adopt the result."""
    root, head = _worker_project(project, monkeypatch, capsys)
    _set_slot(monkeypatch)
    built: list[dict] = []

    class _Recording(_StubEngine):
        def __init__(self, **kw):
            built.append(kw)

    monkeypatch.setattr(cli, "TicketsEngine", _Recording)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})
    assert cli.main(_worker_argv(root, base=head)) == ExitCode.OK
    capsys.readouterr()
    worker_dir = runs.run_dir_for(root, _WORKER)
    worker = load_state(worker_dir)
    worker.record_pause("plan checkpoint for 1.1: review the spec", "plan-checkpoint", _UNIT)
    save_state(worker_dir, worker)
    coord_dir = runs.run_dir_for(root, _COORD)
    coord = load_state(coord_dir)
    coord.record_pause(f"worker run {_WORKER} for 1.1 paused", "worker-drain", _UNIT)
    save_state(coord_dir, coord)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    monkeypatch.setattr(cli, "_reject_store_topology", lambda *_a, **_k: None)

    rc = cli.main(["resume", "--project", str(root), _WORKER])

    assert rc == ExitCode.OK, capsys.readouterr().err
    assert len(built) == 2
    resumed = built[1]["state"]
    assert resumed.run_id == _WORKER and resumed.worker_of == _COORD
    assert resumed.paused_stage is None
    assert not resumed.paused
    assert load_state(coord_dir).paused_stage == "worker-drain"


# ------------------------------------------------------- v7 sweep coordinator

_BUNDLE = "dw-fix-things"


def _sweep_worker_argv(project, *, base: str) -> list[str]:
    argv = _worker_argv(project, base=base)
    argv[argv.index("--worker-unit") + 1] = _BUNDLE
    return argv


def test_sweep_worker_launch_composes_a_seeded_sweep_run(project, capsys, monkeypatch):
    """A worker of a v7 sweep coordinator composes `cli.SweepEngine` (never the
    tickets engine) on a sweep state seeded from its coordinator: the bundle key
    as the only scope, the dispatch base, the slot pair, and the coordinator's
    target and tree pins copied verbatim (the topology is one no classification
    would produce). Its options are forced to one unprompted, non-repeating cycle
    of one bundle under the trigger ``worker`` and frozen in ``sweep.json``; a
    ``resume`` of that worker rebuilds a `SweepEngine` from them.

    Ablation (performed): delete the `parent.run_type == "sweep"` dispatch to
    `_cmd_run_sweep_worker` in `_cmd_run_worker` -> the launch built the tickets
    engine and this FAILED."""
    root, head = _worker_project(
        project,
        monkeypatch,
        capsys,
        coord={"run_type": "sweep", "target_branch": "integration/main"},
    )
    _set_slot(monkeypatch, "2", "3")
    built: list[dict] = []

    class _Recording(_StubEngine):
        def __init__(self, **kw):
            built.append(kw)

    class _NotTickets(_StubEngine):
        def __init__(self, **_kw):
            raise AssertionError("a sweep coordinator's worker built the tickets engine")

    monkeypatch.setattr(cli, "SweepEngine", _Recording)
    monkeypatch.setattr(cli, "TicketsEngine", _NotTickets)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: {r: None for r in cli.ROLES})

    assert cli.main(_sweep_worker_argv(root, base=head)) == ExitCode.OK, capsys.readouterr().err

    assert len(built) == 1
    kw = built[0]
    assert (kw["prompting"], kw["decisions_only"], kw["repeat"]) == (False, False, False)
    assert (kw["max_bundles"], kw["max_cycles"]) == (1, 1)
    worker_dir = runs.run_dir_for(root, _WORKER)
    options = json.loads((worker_dir / "sweep.json").read_text(encoding="utf-8"))
    assert options["trigger"] == "worker"
    assert (options["prompting"], options["decisions_only"], options["repeat"]) == (
        False,
        False,
        False,
    )
    assert (options["max_bundles"], options["max_cycles"]) == (1, 1)
    state = load_state(worker_dir)
    assert state.run_type == "sweep"
    assert kw["state"].worker_of == _COORD
    assert (state.worker_of, state.worker_slot, state.worker_slots) == (_COORD, 2, 3)
    assert state.worker_base == head
    assert (state.story_filter, state.max_stories) == (_BUNDLE, 1)
    assert state.target_branch == "integration/main"
    coord = load_state(runs.run_dir_for(root, _COORD))
    assert state.initiative == coord.initiative == V7_DEFAULT_INITIATIVE
    assert state.initiative_folder == coord.initiative_folder
    assert state.store_topology == {"layout": "T1", "pinned": "by-the-coordinator"}
    out = capsys.readouterr().out
    assert f"sweep {_WORKER} starting (worker of {_COORD}, slot 2/3)" in out
    assert "stub summary" in out

    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    # The sandbox coordinator pins a placeholder store topology; pass that gate.
    monkeypatch.setattr(cli, "_reject_store_topology", lambda *_a, **_k: None)

    rc = cli.main(["resume", "--project", str(root), _WORKER])

    assert rc == ExitCode.OK, capsys.readouterr().err
    assert len(built) == 2
    resumed = built[1]
    assert resumed["state"].run_id == _WORKER and resumed["state"].worker_of == _COORD
    assert resumed["state"].run_type == "sweep"
    assert (resumed["max_bundles"], resumed["max_cycles"]) == (1, 1)
    assert (resumed["prompting"], resumed["repeat"]) == (False, False)


def test_sweep_worker_refuses_a_v6_sweep_coordinator(project, capsys, monkeypatch):
    """A sweep that recorded no initiative and no store topology (a v6 sweep)
    cannot coordinate a worker: the launch refuses before any run dir is minted.

    Ablation (performed): drop the v6-sweep refusal in `workerrun.parent_refusal`
    -> the refusal line was absent and this FAILED."""
    _set_slot(monkeypatch)
    _save_coord(project.project, run_type="sweep")

    rc = cli.main(_sweep_worker_argv(project.project, base="a" * 40))

    assert rc == ExitCode.FAILURE
    assert "a v6 sweep cannot coordinate workers" in capsys.readouterr().err
    assert _run_ids(project.project) == [_COORD]
