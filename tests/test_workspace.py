"""Unit-worktree teardown: the worktree-private submodule clone probe and the
teardowns that report what it finds before they destroy it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import git, remove_tree, submodule_source

from bmad_loop import verify, workspace
from bmad_loop.workspace import (
    UnitWorkspace,
    Workspace,
    close_unit_workspace,
    discard_worktree,
    private_submodule_clone_degrades,
)

RUN_ID = "20260101-000000-aaaa"


def _unit_worktree(project) -> tuple[Path, Path, Path]:
    """``(repo, run_dir, wt)``: a linked worktree on branch ``feat`` under the
    run's worktrees dir, as `open_unit_workspace` mounts one."""
    repo = project.project
    run_dir = repo / ".bmad-loop" / "runs" / RUN_ID
    wt = workspace.unit_worktrees_dir(run_dir) / "unit"
    wt.parent.mkdir(parents=True)
    verify.worktree_add(repo, wt, "feat", "main")
    return repo, run_dir, wt


def _submodule_add(checkout: Path, source: Path, path: str = "vendor/sub") -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(checkout),
            "submodule",
            "add",
            "-q",
            str(source),
            path,
        ],
        check=True,
        capture_output=True,
    )


def _admin_modules(wt: Path) -> Path:
    return Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve() / "modules"


def _committed_submodule(wt: Path, tmp_path: Path) -> tuple[Path, str]:
    """Add + commit ``vendor/sub`` inside ``wt``; return its private clone dir and
    the gitlink sha the worktree's HEAD records."""
    _submodule_add(wt, submodule_source(tmp_path / "sub", "README", "sub\n"))
    git(wt, "commit", "-q", "-m", "add submodule")
    sha = git(wt, "rev-parse", "HEAD:vendor/sub")
    return _admin_modules(wt) / "vendor" / "sub", sha


# ---------------------------------------------------------------- the probe


def test_probe_names_the_clone_and_the_gitlink_it_holds(project, tmp_path):
    repo, _, wt = _unit_worktree(project)
    clone, sha = _committed_submodule(wt, tmp_path)
    assert clone.is_dir()

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert str(clone) in lines[0]
    assert "(checkout vendor/sub)" in lines[0]
    assert f"gitlink commit {sha}" in lines[0]


def test_probe_uncommitted_add_names_the_clone_without_a_gitlink(project, tmp_path):
    repo, _, wt = _unit_worktree(project)
    _submodule_add(wt, submodule_source(tmp_path / "sub", "README", "sub\n"))

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert str(_admin_modules(wt) / "vendor" / "sub") in lines[0]
    assert "(checkout vendor/sub)" in lines[0]
    assert "holds gitlink" not in lines[0]


def test_probe_gitlink_the_clone_lacks_is_not_claimed(project, tmp_path):
    repo, _, wt = _unit_worktree(project)
    _submodule_add(wt, submodule_source(tmp_path / "sub", "README", "sub\n"))
    missing = "1" * 40
    git(wt, "update-index", "--cacheinfo", f"160000,{missing},vendor/sub")
    git(wt, "commit", "-q", "-m", "gitlink to a commit nobody has")
    assert git(wt, "rev-parse", "HEAD:vendor/sub") == missing

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert "holds gitlink" not in lines[0]


def test_probe_ordinary_worktree_reports_nothing(project):
    repo, _, wt = _unit_worktree(project)
    assert private_submodule_clone_degrades(repo, wt) == []


def test_probe_nested_submodule_gets_its_own_line(project, tmp_path):
    repo, _, wt = _unit_worktree(project)
    inner = submodule_source(tmp_path / "inner", "INNER", "inner\n")
    outer = submodule_source(tmp_path / "outer", "README", "outer\n")
    _submodule_add(outer, inner, "deep")
    git(
        outer,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "nest",
    )
    _submodule_add(wt, outer)
    git(
        wt, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", "--recursive"
    )
    git(wt, "commit", "-q", "-m", "add nested submodule")
    outer_clone = _admin_modules(wt) / "vendor" / "sub"
    inner_clone = outer_clone / "modules" / "deep"
    assert inner_clone.is_dir()

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 2, lines
    (outer_line,) = [ln for ln in lines if f"clone {outer_clone} (checkout vendor/sub)" in ln]
    (inner_line,) = [ln for ln in lines if f"clone {inner_clone} (checkout vendor/sub/deep)" in ln]
    assert "gitlink commit" in outer_line
    # the nested gitlink lives in the outer submodule, not the worktree's HEAD
    assert "holds gitlink" not in inner_line


def test_probe_git_fault_is_one_cannot_inspect_line(project, tmp_path, monkeypatch):
    repo, _, wt = _unit_worktree(project)
    _committed_submodule(wt, tmp_path)

    def broken(*args, **kwargs):
        raise verify.GitTimeoutError("git timed out")

    monkeypatch.setattr(verify, "_run_git", broken)

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert lines[0].startswith(f"cannot inspect {wt}")
    assert "git timed out" in lines[0]


@pytest.mark.parametrize("query", ["--absolute-git-dir", "--git-common-dir"])
def test_probe_admin_dir_query_refused_is_one_cannot_inspect_line(
    project, tmp_path, monkeypatch, query
):
    """Ablation (performed): restore ``return []`` on the query's nonzero rc —
    the probe reports no clones and this FAILS."""
    repo, _, wt = _unit_worktree(project)
    _committed_submodule(wt, tmp_path)
    real = verify.git_bytes

    def refuse(repo_arg, *args, **kwargs):
        if args == ("rev-parse", query):
            return subprocess.CompletedProcess(["git", *args], 128, b"", b"fatal: simulated\n")
        return real(repo_arg, *args, **kwargs)

    monkeypatch.setattr(verify, "git_bytes", refuse)

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert lines[0].startswith(f"cannot inspect {wt}")
    assert f"rev-parse {query}" in lines[0] and "fatal: simulated" in lines[0]


def test_probe_admin_entry_already_dropped_reports_nothing(project, tmp_path):
    """git refuses a worktree whose admin dir is gone (the gh-139 teardown race),
    but there is then nothing left to destroy: no line, not a fault.
    Ablation (performed): drop the `_admin_dir_gone` arm — a cannot-inspect line
    appears and this FAILS."""
    repo, _, wt = _unit_worktree(project)
    _committed_submodule(wt, tmp_path)
    remove_tree(_admin_modules(wt).parent)

    assert private_submodule_clone_degrades(repo, wt) == []


def test_probe_unparseable_gitfile_is_one_cannot_inspect_line(project):
    repo, _, wt = _unit_worktree(project)
    # Git for Windows marks the gitfile hidden, and Windows refuses a truncating
    # create ("w") over a hidden file; rewriting the open file in place works.
    with open(wt / ".git", "r+b") as fh:
        fh.truncate()
        fh.write(b"not a gitfile\n")

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert lines[0].startswith(f"cannot inspect {wt}")


def test_probe_walk_fault_is_one_cannot_inspect_line(project, tmp_path, monkeypatch):
    repo, _, wt = _unit_worktree(project)
    _committed_submodule(wt, tmp_path)

    def unreadable(modules):
        raise PermissionError(13, "Permission denied", str(modules))

    monkeypatch.setattr(workspace, "_submodule_clone_dirs", unreadable)

    lines = private_submodule_clone_degrades(repo, wt)

    assert len(lines) == 1, lines
    assert lines[0].startswith(f"cannot inspect {wt}")
    assert "Permission denied" in lines[0]


def test_probe_main_worktree_and_unregistered_path_report_nothing(project, tmp_path):
    """The main checkout's submodule clones live in the shared ``.git/modules``,
    which no worktree teardown touches; a plain dir resolves to that checkout."""
    repo = project.project
    _submodule_add(repo, submodule_source(tmp_path / "sub", "README", "sub\n"))
    assert (repo / ".git" / "modules" / "vendor" / "sub").is_dir()
    plain = repo / ".bmad-loop" / "runs" / RUN_ID / "worktrees" / "plain"
    plain.mkdir(parents=True)

    assert private_submodule_clone_degrades(repo, repo) == []
    assert private_submodule_clone_degrades(repo, plain) == []


# ------------------------------------------------------------- the teardowns


def _unit(project, wt: Path) -> UnitWorkspace:
    return UnitWorkspace(
        workspace=Workspace.default(project),
        repo_root=project.project,
        branch="feat",
        path=wt,
        baseline=git(project.project, "rev-parse", "main"),
    )


def test_close_unit_workspace_success_reports_the_destroyed_clone(project, tmp_path):
    """Ablation (performed): remove the probe call from close_unit_workspace's
    teardown tail — no line reaches the callback and this FAILS."""
    _, run_dir, wt = _unit_worktree(project)
    clone, sha = _committed_submodule(wt, tmp_path)
    degraded: list[str] = []

    close_unit_workspace(
        _unit(project, wt),
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="unit",
        on_teardown_degraded=degraded.append,
    )

    assert len(degraded) == 1, degraded
    assert str(clone) in degraded[0]
    assert f"gitlink commit {sha}" in degraded[0]
    assert not wt.exists()
    assert not clone.exists()  # the loss the line records


def test_close_unit_workspace_keep_failed_reports_no_clone(project, tmp_path):
    _, run_dir, wt = _unit_worktree(project)
    clone, _ = _committed_submodule(wt, tmp_path)
    degraded: list[str] = []

    close_unit_workspace(
        _unit(project, wt),
        success=False,
        keep_failed=True,
        run_dir=run_dir,
        unit_key="unit",
        on_teardown_degraded=degraded.append,
    )

    assert degraded == []
    assert wt.is_dir()
    assert clone.is_dir()


def test_discard_worktree_reports_the_destroyed_clone(project, tmp_path):
    """Ablation (performed): remove the probe call from discard_worktree — no
    line reaches the callback and this FAILS."""
    repo, run_dir, wt = _unit_worktree(project)
    clone, sha = _committed_submodule(wt, tmp_path)
    degraded: list[str] = []

    discard_worktree(repo, str(wt), "feat", run_dir=run_dir, on_teardown_degraded=degraded.append)

    assert len(degraded) == 1, degraded
    assert str(clone) in degraded[0]
    assert f"gitlink commit {sha}" in degraded[0]
    assert not wt.exists()
    assert not verify.branch_exists(repo, "feat")
