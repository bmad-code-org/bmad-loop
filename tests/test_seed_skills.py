"""Unit tests for scripts/seed_skills.py — the reseed that keeps the gitignored
dev-workspace skill forks (.claude/skills, .agents/skills) byte-identical to the
canonical skills/ source after a version bump.

The module's paths and skill list are module-level globals, so each test points
them at a throwaway tmp workspace via monkeypatch rather than touching the real
repo trees.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import seed_skills  # noqa: E402


def _build_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, trees: tuple[str, ...]):
    """Lay out canonical + fork trees under tmp_path and repoint the module at
    them. Returns (canonical_skill_dir, {tree: fork_skill_dir})."""
    canonical = tmp_path / "skills" / "demo-skill"
    canonical.mkdir(parents=True)
    (canonical / "SKILL.md").write_text("canonical body\n")
    (canonical / "assets").mkdir()
    (canonical / "assets" / "module.yaml").write_text("module_version: 9.9.9\n")

    forks = {}
    for tree in trees:
        fork = tmp_path / tree / "demo-skill"
        fork.mkdir(parents=True)
        (fork / "SKILL.md").write_text("stale body\n")  # drifted on purpose
        forks[tree] = fork

    monkeypatch.setattr(seed_skills, "ROOT", tmp_path)
    monkeypatch.setattr(seed_skills, "SKILLS_SRC", canonical.parent)
    monkeypatch.setattr(seed_skills, "FORK_TREES", trees)
    monkeypatch.setattr(seed_skills, "MODULE_SKILLS", ("demo-skill",))
    return canonical, forks


def test_check_detects_drift(monkeypatch, tmp_path, capsys):
    _build_workspace(monkeypatch, tmp_path, (".claude/skills",))
    assert seed_skills.run(check=True) == 1
    assert "drift detected" in capsys.readouterr().err


def test_reseed_fixes_drift(monkeypatch, tmp_path):
    canonical, forks = _build_workspace(monkeypatch, tmp_path, (".claude/skills", ".agents/skills"))
    assert seed_skills.run(check=False) == 0
    # Both forks now byte-match canonical, including the nested asset.
    for fork in forks.values():
        assert not seed_skills.drift(canonical, fork)
        assert (fork / "assets" / "module.yaml").read_text() == "module_version: 9.9.9\n"
    # And a follow-up --check is clean.
    assert seed_skills.run(check=True) == 0


def test_reseed_prunes_extra_fork_files(monkeypatch, tmp_path):
    canonical, forks = _build_workspace(monkeypatch, tmp_path, (".claude/skills",))
    stray = forks[".claude/skills"] / "leftover.md"
    stray.write_text("should be removed\n")
    seed_skills.run(check=False)
    assert not stray.exists()


def test_missing_fork_tree_is_skipped(monkeypatch, tmp_path, capsys):
    # No .claude/.agents trees present at all (the CI shape).
    canonical = tmp_path / "skills" / "demo-skill"
    canonical.mkdir(parents=True)
    (canonical / "SKILL.md").write_text("body\n")
    monkeypatch.setattr(seed_skills, "ROOT", tmp_path)
    monkeypatch.setattr(seed_skills, "SKILLS_SRC", canonical.parent)
    monkeypatch.setattr(seed_skills, "FORK_TREES", (".claude/skills", ".agents/skills"))
    monkeypatch.setattr(seed_skills, "MODULE_SKILLS", ("demo-skill",))
    assert seed_skills.run(check=False) == 0
    assert "nothing to reseed" in capsys.readouterr().out


def test_missing_canonical_skill_is_fatal(monkeypatch, tmp_path):
    _build_workspace(monkeypatch, tmp_path, (".claude/skills",))
    monkeypatch.setattr(seed_skills, "MODULE_SKILLS", ("does-not-exist",))
    with pytest.raises(SystemExit) as exc:
        seed_skills.run(check=False)
    assert "canonical skill missing" in str(exc.value)


def test_main_rejects_bad_args(monkeypatch, tmp_path):
    _build_workspace(monkeypatch, tmp_path, (".claude/skills",))
    with pytest.raises(SystemExit):
        seed_skills.main(["--bogus"])


def _link_claude_fork_to_agents(tmp_path: Path) -> Path:
    """Replace the .claude fork with the relative symlink the BMAD installer lays
    down (``.claude/skills/<skill> -> ../../.agents/skills/<skill>``)."""
    link = tmp_path / ".claude/skills" / "demo-skill"
    shutil.rmtree(link)
    link.symlink_to(Path("..", "..", ".agents", "skills", "demo-skill"), target_is_directory=True)
    return link


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need privileges on Windows")
def test_reseed_leaves_symlinked_fork_and_reseeds_its_target(monkeypatch, tmp_path, capsys):
    # The .claude tree is walked first; its fork is a link into the drifted
    # .agents fork. Reseed must not rmtree the link, and must still fix .agents.
    canonical, forks = _build_workspace(monkeypatch, tmp_path, (".claude/skills", ".agents/skills"))
    link = _link_claude_fork_to_agents(tmp_path)
    assert seed_skills.run(check=False) == 0
    assert link.is_symlink()
    assert not seed_skills.drift(canonical, forks[".agents/skills"])
    assert "left symlinked forks in place" in capsys.readouterr().out
    assert seed_skills.run(check=True) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need privileges on Windows")
def test_check_reports_drift_through_symlinked_fork(monkeypatch, tmp_path, capsys):
    _build_workspace(monkeypatch, tmp_path, (".claude/skills", ".agents/skills"))
    _link_claude_fork_to_agents(tmp_path)
    assert seed_skills.run(check=True) == 1
    assert ".claude/skills/demo-skill: content differs: SKILL.md" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need privileges on Windows")
def test_reseed_refuses_symlinked_fork_outside_fork_trees(monkeypatch, tmp_path):
    canonical, forks = _build_workspace(monkeypatch, tmp_path, (".claude/skills",))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "SKILL.md").write_text("not a fork\n")
    link = forks[".claude/skills"]
    shutil.rmtree(link)
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(SystemExit) as exc:
        seed_skills.run(check=False)
    assert ".claude/skills/demo-skill is a symlink" in str(exc.value)
    assert link.is_symlink()
    assert (elsewhere / "SKILL.md").read_text() == "not a fork\n"


def _agents_other_skill(tmp_path: Path) -> Path:
    """A real directory in the sibling tree, but for a different skill."""
    other = tmp_path / ".agents/skills" / "other-skill"
    other.mkdir()
    (other / "SKILL.md").write_text("other skill\n")
    return other / "SKILL.md"


def _agents_fork_is_link_too(tmp_path: Path) -> Path:
    """The sibling fork is itself a symlink (to a dir outside the fork trees), so
    no tree's pass reseeds the directory both links resolve to."""
    outside = tmp_path / "outside" / "demo-skill"
    outside.mkdir(parents=True)
    (outside / "SKILL.md").write_text("outside\n")
    sibling = tmp_path / ".agents/skills" / "demo-skill"
    shutil.rmtree(sibling)
    sibling.symlink_to(Path("..", "..", "outside", "demo-skill"), target_is_directory=True)
    return outside / "SKILL.md"


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need privileges on Windows")
@pytest.mark.parametrize(
    ("setup", "target"),
    [
        (_agents_other_skill, ("..", "..", ".agents", "skills", "other-skill")),
        (_agents_fork_is_link_too, ("..", "..", ".agents", "skills", "demo-skill")),
    ],
    ids=["sibling-tree-different-skill", "sibling-fork-is-a-link"],
)
def test_reseed_refuses_link_not_served_by_a_real_sibling_fork(
    monkeypatch, tmp_path, setup, target
):
    # Each case resolves into (or through) the sibling tree but not to a real
    # same-skill fork that tree's pass would reseed — so the link is refused.
    _build_workspace(monkeypatch, tmp_path, (".claude/skills", ".agents/skills"))
    untouched = setup(tmp_path)
    before = untouched.read_text()
    link = tmp_path / ".claude/skills" / "demo-skill"
    shutil.rmtree(link)
    link.symlink_to(Path(*target), target_is_directory=True)
    with pytest.raises(SystemExit) as exc:
        seed_skills.run(check=False)
    assert ".claude/skills/demo-skill is a symlink" in str(exc.value)
    assert link.is_symlink()
    assert untouched.read_text() == before


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need privileges on Windows")
def test_reseed_function_refuses_a_symlink(tmp_path):
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked fork"):
        seed_skills.reseed(canonical, link)
    assert link.is_symlink() and target.is_dir()
