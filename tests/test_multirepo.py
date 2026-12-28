"""Sibling-repository workspaces (`bmad_loop.multirepo`).

The sandbox is a parent folder outside Git holding the documents repository
(``sandbox``, the ``project`` fixture) beside ``backend``, ``frontend`` and
``mobile``. Stories target backend and frontend; mobile is the control nothing may
touch. Sessions are scripted, so no test consumes a token.
"""

import contextlib
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import (
    _FAIL,
    _OK,
    copy_project,
    git,
    install_base_skills,
    install_bmad_config,
    machine_json,
)
from test_engine_worktree import (
    commit_sprint,
    wt_bad_dev,
    wt_dev_effect,
    wt_policy,
    wt_review_effect,
)

from bmad_loop import (
    bmadconfig,
    cli,
    integrationlock,
    multirepo,
    policy,
    runs,
    ticketlayout,
    verify,
)
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.engine import Engine, RunPaused
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import PAUSE_ESCALATION, Phase, RunState, StoryTask
from bmad_loop.platform_util import file_lock

KEY = "1-1-a"
PAIR = ("backend", "frontend")
CONFIG = """
[workspace]
enabled = true
bmad = "sandbox"
repos = { backend = "backend", frontend = "frontend", mobile = "mobile" }
"""
CHECKS = """
[workspace.verify]
backend = ["git status --short"]
frontend = ["git status --short"]

[[workspace.integration]]
repos = ["backend", "frontend"]
command = "git -C backend status --short"
"""


@pytest.fixture
def siblings(project, _project_template):
    parent = project.project.parent
    for name in (*PAIR, "mobile"):
        copy_project(_project_template, parent / name)
    (parent / ".bmad-loop").mkdir(exist_ok=True)
    (parent / ".bmad-loop" / "policy.toml").write_text(CONFIG)
    return parent


def workspace(extra: str = "") -> policy.WorkspacePolicy:
    return policy.loads(CONFIG + extra).workspace


def workspace_policy(extra: str = CHECKS, limits=None, **scm) -> policy.Policy:
    base = wt_policy(limits=limits)
    return replace(base, workspace=workspace(extra), scm=replace(base.scm, **scm))


def assign(project, repos: str = "[backend, frontend]") -> None:
    (project.implementation_artifacts / "story-repos.yaml").write_text(f"{KEY}: {repos}\n")
    commit_sprint(project, {KEY: "ready-for-dev"})


def build(siblings, project, script, *, pol=None, state=None) -> Engine:
    run_dir = siblings / ".bmad-loop" / "runs" / "test"
    return Engine(
        paths=project,
        policy=pol or workspace_policy(),
        adapter=MockAdapter(list(script)),
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state
        or RunState(
            run_id="test",
            project=str(siblings),
            repo_root=str(project.project),
            started_at="now",
            policy_snapshot=(pol or workspace_policy()).to_dict(),
        ),
    )


def resume(siblings, project, engine, script=(), *, pol=None) -> Engine:
    state = load_state(engine.run_dir)
    assert not state.finished
    state.clear_pause()
    return build(siblings, project, script, pol=pol or engine.policy, state=state)


def dev(project, *names, text="change", then=None):
    """A scripted dev session editing the item's own checkouts, never its cwd."""

    def effect(spec):
        checkouts = checkouts_of(spec)
        for name in checkouts.keys() & set(names):
            (Path(checkouts[name]["checkout"]) / "src.txt").write_text(f"{name} {text}\n")
        if then is not None:
            then(checkouts)
        return wt_dev_effect(project, KEY, write_src=False)(spec)

    return effect


def checkouts_of(spec) -> dict[str, dict[str, str]]:
    """What the prompt told the session, which is all a real one has to go by."""
    text = spec.prompt.split("separate Git checkouts: ", 1)[1]
    return json.JSONDecoder().raw_decode(text)[0]


def head(siblings, name: str) -> str:
    return verify.rev_parse_head(siblings / name)


def content(siblings, name: str) -> str:
    return (siblings / name / "src.txt").read_text()


@pytest.mark.parametrize("failure", ["review", "usage"])
def test_review_tip_survives_interruption(siblings, project, monkeypatch, failure):
    assign(project)
    backend = siblings / "backend"
    base = head(siblings, "backend")
    dispatched = []

    def review(spec):
        dispatched.append(load_state(engine.run_dir).tasks[KEY].code_repos["backend"].copy())
        git(backend, "commit", "-qam", "review attempt")
        if failure == "review":
            raise RuntimeError("interrupted review")
        return wt_review_effect(project, KEY, True)(spec)

    def usage(result):
        if dispatched:
            raise RuntimeError("interrupted usage")

    engine = build(
        siblings, project, [dev(project, *PAIR), review], pol=workspace_policy(isolation="none")
    )
    monkeypatch.setattr(engine.adapters["review"], "read_usage", usage)
    summary = engine.run()
    assert summary.crashed and f"interrupted {failure}" in str(summary.crash_error), summary
    record = load_state(engine.run_dir).tasks[KEY].code_repos["backend"]
    assert record["tip"] == head(siblings, "backend") != base
    assert "tip" not in dispatched[0]


def rows(engine, kind: str) -> list[dict]:
    return [e for e in Journal(engine.run_dir).entries() if e.get("kind") == kind]


def code_worktrees(siblings, name: str) -> list[Path]:
    return [p for p in verify.worktree_list(siblings / name) if p.resolve() != siblings / name]


# ------------------------------------------------------------ configuration


def test_paths_resolve_to_the_documents_repository(siblings, project):
    install_bmad_config(project)
    assert bmadconfig.load_paths(siblings).project == project.project


@pytest.mark.parametrize(
    "folder,setting", [("sandbox", "workspace.bmad"), ("backend", "workspace.repos.backend")]
)
def test_workspace_symlink_loop_is_a_config_error(siblings, monkeypatch, folder, setting):
    # Python 3.11 and 3.12 raise RuntimeError on a loop even with strict=False.
    resolve = Path.resolve

    def resolve_with_loop(path, *args, **kwargs):
        if path == siblings / folder:
            raise RuntimeError("Symlink loop")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_with_loop)
    with pytest.raises(bmadconfig.BmadConfigError, match=rf"policy\.toml.*{setting}.*Symlink loop"):
        bmadconfig.load_paths(siblings)


@pytest.mark.parametrize(
    "bmad,repos,setting,why",
    [
        ("sandbox", {"x": "sandbox"}, "workspace.repos.x", "duplicate"),
        ("sandbox", {"x": "nowhere"}, "workspace.repos.x", "no Git checkout"),
        ("sandbox", {"x": "../outside"}, "workspace.repos.x", "directly under"),
        ("sandbox", {"x": "backend/nested"}, "workspace.repos.x", "directly under"),
        ("nowhere", {"x": "backend"}, "workspace.bmad", "no Git checkout"),
    ],
)
def test_roots_name_the_offending_setting(siblings, bmad, repos, setting, why):
    cfg = policy.WorkspacePolicy(enabled=True, bmad=bmad, repos=tuple(repos.items()))
    with pytest.raises(multirepo.WorkspaceError, match=f"{setting}.*{why}"):
        multirepo.roots(siblings, cfg)


def test_targets_are_never_guessed():
    cfg = workspace()
    assert multirepo.targets(cfg, ["frontend", "backend"], "here") == PAIR
    sole = replace(cfg, repos=(("backend", "backend"),))
    assert multirepo.targets(sole, None, "here") == ("backend",)
    for invalid in (None, [], "backend", ["unknown"], ["frontend", "frontend"]):
        with pytest.raises(multirepo.WorkspaceError, match="here: set repos"):
            multirepo.targets(cfg, invalid, "here")


def test_a_stories_manifest_entry_names_its_repos(siblings, project):
    folder = project.project / "epic"
    folder.mkdir()
    (folder / "stories.yaml").write_text("- id: '1'\n  repos: [mobile]\n- id: '2'\n")
    assert multirepo.resolve_item(project, workspace(), "1", "epic") == ("mobile",)
    problems = multirepo.unmapped_items(project, workspace(), "stories", "epic")
    assert len(problems) == 1 and "stories.yaml (2)" in problems[0]


@pytest.mark.parametrize(
    "text",
    ["- id: '1'\n  repos: [mobile\n", "just text\n", "- 1\n- 2\n"],
    ids=["yaml", "str", "ints"],
)
def test_a_malformed_manifest_is_a_finding_not_a_crash(siblings, project, capsys, text):
    install_bmad_config(project)
    folder = project.project / "epic"
    folder.mkdir()
    (folder / "stories.yaml").write_text(text)
    with pytest.raises(multirepo.WorkspaceError, match="stories.yaml"):
        multirepo.unmapped_items(project, workspace(), "stories", "epic")
    argv = ["validate", "--project", str(siblings), "--spec", "epic", "--json"]
    findings = machine_json(argv, capsys, rc=1)["findings"]
    (finding,) = [f for f in findings if f["check"] == "workspace.targets"]
    assert finding["severity"] == "warning" and "cannot read" in finding["message"]


APPS = """
[workspace.apps.shop]
backend = "backend"
frontend = ["frontend", "mobile"]

[workspace.apps.admin]
backend = "backend"
"""


def test_workspace_apps_are_optional_and_share_repositories(siblings):
    assert "apps" not in policy.loads(CONFIG).to_dict()["workspace"]
    cfg = workspace(APPS)
    assert cfg.shared_repos == ("backend",)
    assert dict(cfg.apps[0].roles)["frontend"] == ("frontend", "mobile")
    path = siblings / ".bmad-loop" / "policy.toml"
    path.write_text(CONFIG + APPS)
    assert policy.load_workspace(path) == cfg


@pytest.mark.parametrize(
    "bad",
    [
        'shop = "backend"',
        '"bad name" = {web = "frontend"}',
        "shop = {}",
        'shop = {backend = "missing"}',
        "shop = {frontend = []}",
        'shop = {frontend = ["frontend", "frontend"]}',
        'shop = {frontend = ["frontend", 2]}',
        'shop = {"bad role" = "mobile"}',
    ],
)
def test_invalid_workspace_apps_name_the_setting(bad):
    with pytest.raises(policy.PolicyError, match=r"workspace[.]apps"):
        workspace("[workspace.apps]\n" + bad)


def test_app_context_reaches_both_sessions_without_expanding_scope(siblings, project):
    assign(project, "[backend]")
    pol = workspace_policy(APPS + CHECKS)
    engine = build(
        siblings, project, [dev(project, "backend"), wt_review_effect(project, KEY, True)], pol=pol
    )
    assert engine.run().done == 1
    sessions = engine.adapters["dev"].sessions
    assert [spec.role for spec in sessions] == ["dev", "review"]
    for spec in sessions:
        assert set(checkouts_of(spec)) == {"backend"}
        assert "shop" in spec.prompt and "admin" in spec.prompt
        assert "shared" in spec.prompt and "mobile" in spec.prompt
    assert multirepo.effective_commands(pol, ["backend"]) == ("git status --short",)


def test_workspace_policy_refuses_auto_sweeps():
    with pytest.raises(policy.PolicyError, match="sweep.auto"):
        policy.loads(CONFIG + '[sweep]\nauto = "run-end"\n')


def test_resolving_paths_judges_the_workspace_table_alone(siblings, recwarn):
    path = siblings / ".bmad-loop" / "policy.toml"
    path.write_text(CONFIG + '[engine]\nname = ""\n[gates]\nmode = "no such mode"\n')
    assert policy.load_workspace(path).enabled
    assert not recwarn.list
    path.write_text("[workspace\n")
    assert not policy.load_workspace(path).enabled
    assert not policy.load_workspace(siblings / "missing.toml").enabled


def test_documents_are_isolated_even_when_code_is_in_place():
    in_place = policy.loads(CONFIG + '[scm]\nisolation = "none"\n')
    assert (in_place.scm.isolation, in_place.unit_isolation) == ("none", "worktree")
    assert policy.loads("").unit_isolation == "none"


# ------------------------------------------------------------- verification


@pytest.mark.parametrize(
    "names,ran",
    [
        (("backend",), ["backend"]),
        (PAIR, ["backend", "frontend", "backend+frontend"]),
        ((*PAIR, "mobile"), ["backend", "frontend", "mobile", "backend+frontend"]),
    ],
)
def test_integration_checks_run_once_when_their_repos_are_all_there(siblings, names, ran):
    pol = workspace_policy(
        f'[[workspace.integration]]\nrepos = ["backend", "frontend"]\ncommand = "{_OK}"\n'
    )
    pol = replace(pol, verify=replace(pol.verify, commands=(_OK,)))
    records = {name: {"active": str(siblings / name)} for name in names}
    results = multirepo.commands(pol, records)
    assert [r.label for r in results] == ran
    assert [r.command for r in results] == [_OK] * len(ran)
    assert len(multirepo.effective_commands(pol, names)) == len(ran)


def test_a_failed_repo_check_spares_the_integration_check(siblings):
    pol = workspace_policy(
        f'[workspace.verify]\nbackend = ["{_OK}"]\nfrontend = ["{_FAIL}"]\n'
        f'[[workspace.integration]]\nrepos = ["backend", "frontend"]\ncommand = "{_OK}"\n'
    )
    records = {name: {"active": str(siblings / name)} for name in PAIR}
    results = multirepo.commands(pol, records)
    assert [(r.label, r.returncode) for r in results] == [("backend", 0), ("frontend", 1)]


def test_a_windows_failure_is_judged_by_the_command_that_ran(siblings, monkeypatch):
    """The label must not read as the program, and a repo-relative tool is looked up
    in the checkout it ran in, not in the documents."""
    tool = siblings / "backend" / "tools" / "check.bat"
    tool.parent.mkdir()
    tool.write_text("exit 1\n")
    monkeypatch.setattr(verify.sys, "platform", "win32")
    result = verify.CommandResult(
        "tools\\check.bat" if verify.os.sep == "\\" else "tools/check.bat",
        1,
        "2 checks failed",
        label="backend",
        cwd=siblings / "backend",
    )
    outcome = verify.verify_command_results_outcome([result], siblings / "sandbox")
    assert outcome.fixable and not outcome.env_fault, outcome.reason
    assert "[backend] tools" in outcome.reason


@pytest.mark.parametrize(
    "extra,probed",
    [
        ("", False),
        (f'[workspace.verify]\nbackend = ["{_OK}"]\n', True),
        (f'[workspace.verify]\nmobile = ["{_OK}"]\n', False),
        (f'[[workspace.integration]]\nrepos=["backend","frontend"]\ncommand="{_OK}"\n', True),
    ],
    ids=["none", "own", "other-repo", "integration"],
)
def test_probes_run_when_the_item_has_any_check(siblings, extra, probed):
    pol = workspace_policy(extra)
    pol = replace(pol, environment=replace(pol.environment, probes=(_FAIL,)))
    commands = multirepo.effective_commands(pol, PAIR)
    assert verify.preflight_required(pol, commands) is probed
    records = {name: {"active": str(siblings / name)} for name in PAIR}
    outcome = verify.verify_commands_outcome(pol, siblings / "sandbox", records=records)
    assert outcome.ok is not probed


# --------------------------------------------------------------- whole runs


@pytest.mark.parametrize("isolation", ["worktree", "none"])
def test_one_story_lands_in_both_repos(siblings, project, isolation):
    assign(project)
    mobile = head(siblings, "mobile")
    board_during: list[str] = []

    def review(spec):
        diff = next((siblings / ".bmad-loop").rglob("changes.diff")).read_text()
        # src.txt exists in both repositories: the headings tell them apart
        backend, frontend = diff.split("### Repo frontend")
        assert "+backend change" in backend and "+frontend change" in frontend
        board_during.append(project.sprint_status.read_text())
        return wt_review_effect(project, KEY, True)(spec)

    engine = build(
        siblings, project, [dev(project, *PAIR), review], pol=workspace_policy(isolation=isolation)
    )
    summary = engine.run()
    assert summary.done == 1 and not summary.paused, str(summary)
    assert [content(siblings, name) for name in PAIR] == ["backend change\n", "frontend change\n"]
    assert head(siblings, "mobile") == mobile
    assert "done" in project.sprint_status.read_text()
    assert "done" not in board_during[0]  # private until the code landed
    assert not code_worktrees(siblings, "backend")


def test_an_unchanged_repo_is_checked_but_gets_no_commit(siblings, project):
    assign(project)
    backend = head(siblings, "backend")
    engine = build(
        siblings, project, [dev(project, "frontend"), wt_review_effect(project, KEY, True)]
    )
    assert engine.run().done == 1
    assert head(siblings, "backend") == backend
    assert content(siblings, "frontend") == "frontend change\n"
    assert {r["repo"]: r["changed"] for r in rows(engine, "workspace-commit")} == {
        "backend": False,
        "frontend": True,
    }


def test_a_documents_only_change_never_completes(siblings, project):
    assign(project)
    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1))
    engine = build(siblings, project, [dev(project)], pol=pol)
    summary = engine.run()
    # rejected by the session's own verification, not first at the commit
    assert summary.deferred == 1 and not summary.paused, str(summary)
    assert "done" not in project.sprint_status.read_text()


def test_missing_metadata_pauses_before_any_session(siblings, project):
    commit_sprint(project, {KEY: "ready-for-dev"})
    engine = build(siblings, project, [])
    summary = engine.run()
    assert summary.paused and "story-repos.yaml" in str(summary.paused_reason)
    (project.implementation_artifacts / "story-repos.yaml").write_text(f"{KEY}: [mobile]\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-qm", "map")
    script = [dev(project, "mobile"), wt_review_effect(project, KEY, True)]
    assert resume(siblings, project, engine, script).run().done == 1
    assert content(siblings, "mobile") == "mobile change\n"


def test_a_repo_without_commands_is_journaled(siblings, project):
    assign(project, "[mobile]")
    script = [dev(project, "mobile"), wt_review_effect(project, KEY, True)]
    engine = build(siblings, project, script)
    assert engine.run().done == 1
    assert {r["repo"] for r in rows(engine, "workspace-unverified")} == {"mobile"}


def test_a_dirty_target_checkout_is_refused_untouched(siblings, project):
    assign(project)
    (siblings / "frontend" / "src.txt").write_text("mine\n")
    engine = build(siblings, project, [])
    summary = engine.run()
    assert summary.paused and "uncommitted changes" in str(summary.paused_reason)
    assert content(siblings, "frontend") == "mine\n"
    assert not code_worktrees(siblings, "backend")  # checked before the first mount


def test_sandboxed_sessions_are_refused_not_widened(siblings, project):
    assign(project)
    pol = workspace_policy()
    pol = replace(pol, adapter=replace(pol.adapter, permission_mode="sandboxed"))
    summary = build(siblings, project, [], pol=pol).run()
    assert summary.paused and "permission_mode" in str(summary.paused_reason)


@pytest.mark.parametrize("usage_crash", [False, True])
def test_an_edit_in_an_unselected_repo_pauses_and_is_kept(
    siblings, project, usage_crash, monkeypatch
):
    assign(project)
    stray = siblings / "mobile" / "src.txt"
    script = [dev(project, *PAIR, then=lambda _: stray.write_text("stray\n"))]
    engine = build(siblings, project, script)
    if usage_crash:

        def interrupted(result):
            raise RuntimeError("usage interrupted")

        monkeypatch.setattr(engine.adapters["dev"], "read_usage", interrupted)
        assert engine.run().crashed
        engine = resume(siblings, project, engine)
    summary = engine.run()
    assert summary.paused and str(siblings / "mobile") in str(summary.paused_reason)
    assert stray.read_text() == "stray\n"
    # the finished session is recorded, so a resume goes on to its review
    git(siblings / "mobile", "checkout", "--", "src.txt")
    resumed = resume(siblings, project, engine, [wt_review_effect(project, KEY, True)])
    assert resumed.run().done == 1


@pytest.mark.parametrize("max_parallel", [1, 2])
def test_a_commit_in_an_unselected_repo_is_noticed(siblings, max_parallel, monkeypatch):
    """A commit leaves the checkout clean, so cleanliness alone would miss it. In a
    parallel run another ticket's landing is the one move that is expected."""
    pol = workspace_policy(max_parallel=max_parallel)
    task = StoryTask(story_key="1.1", epic=0)
    backend = siblings / "backend"
    before = multirepo.observe_bystanders(siblings, pol, task)
    assert multirepo.changed_bystanders(before, pol, set) == []

    git(backend, "commit", "--allow-empty", "-qm", "moved")
    moved = head(siblings, "backend")
    assert multirepo.changed_bystanders(before, pol, set) == [backend]
    landed = multirepo.changed_bystanders(before, pol, lambda: {moved})
    assert landed == ([] if max_parallel == 2 else [backend])

    # a landing seen halfway through its checkout has settled a moment later
    (backend / "src.txt").write_text("half merged\n")
    monkeypatch.setattr(multirepo.time, "sleep", lambda _: git(backend, "checkout", "."))
    if max_parallel == 2:
        assert multirepo.changed_bystanders(before, pol, lambda: {moved}) == []


def test_dirt_in_an_unselected_repo_is_compared_not_excused(siblings):
    pol = workspace_policy(max_parallel=2)
    mobile = siblings / "mobile" / "src.txt"
    mobile.write_text("mine\n")
    before = multirepo.observe_bystanders(siblings, pol, StoryTask(story_key="1.1", epic=0))
    assert multirepo.changed_bystanders(before, pol, set) == []
    mobile.write_text("the session's\n")
    assert multirepo.changed_bystanders(before, pol, set) == [siblings / "mobile"]


def unreadable_submodule(repo: Path) -> None:
    """A submodule nobody initialized, with a file in its folder. Git calls such a
    checkout clean, yet cannot say whether that folder changes."""
    link = f"160000,{verify.rev_parse_head(repo)},vendor/sub"
    git(repo, "update-index", "--add", "--cacheinfo", link)
    (repo / ".gitmodules").write_text('[submodule "sub"]\n\tpath = vendor/sub\n\turl = ./x\n')
    git(repo, "add", ".gitmodules")
    git(repo, "commit", "-qm", "submodule")
    (repo / "vendor" / "sub").mkdir(parents=True)
    (repo / "vendor" / "sub" / "local.txt").write_text("mine\n")


@pytest.mark.parametrize("max_parallel", [1, 2])
@pytest.mark.parametrize("before", [True, False], ids=["before", "during"])
def test_an_unused_checkout_that_cannot_be_compared_pauses(siblings, project, max_parallel, before):
    assign(project)
    mobile = siblings / "mobile"
    if before:
        unreadable_submodule(mobile)
        assert verify.worktree_clean(mobile)
    spoil = None if before else lambda _checkouts: unreadable_submodule(mobile)
    script = [dev(project, *PAIR, then=spoil), wt_review_effect(project, KEY, True)]
    engine = build(siblings, project, script, pol=workspace_policy(max_parallel=max_parallel))
    summary = engine.run()
    assert summary.paused and not summary.crashed, str(summary)
    assert f"{mobile} holds" in str(summary.paused_reason)
    assert "vendor/sub" in str(summary.paused_reason)

    (mobile / "vendor" / "sub" / "local.txt").unlink()
    if not before:
        # The first pause could not compare this checkout. Once readable, its
        # new submodule commit still needs to be reported before review.
        engine = resume(siblings, project, engine)
        retry = engine.run()
        assert retry.paused and f"{mobile} changed during" in str(retry.paused_reason)
        script = script[1:]
    assert resume(siblings, project, engine, script).run().done == 1


def test_a_rewind_to_an_earlier_landing_is_not_a_landing(siblings):
    """Another ticket only ever moves a target forward."""
    pol = workspace_policy(max_parallel=2)
    backend = siblings / "backend"
    landings = []
    for name in ("first", "second", "third"):
        git(backend, "commit", "--allow-empty", "-qm", name)
        landings.append(head(siblings, "backend"))
    first, second, third = landings
    git(backend, "reset", "-q", "--hard", second)
    before = multirepo.observe_bystanders(siblings, pol, StoryTask(story_key="1.1", epic=0))
    git(backend, "reset", "-q", "--hard", third)
    assert multirepo.changed_bystanders(before, pol, lambda: set(landings)) == []
    git(backend, "reset", "-q", "--hard", first)
    assert multirepo.changed_bystanders(before, pol, lambda: set(landings)) == [backend]


def test_a_worker_refuses_repos_its_ticket_did_not_reserve(siblings, project):
    assign(project, "[frontend]")
    engine = build(siblings, project, [])
    engine.state.worker_of = "coordinator"
    engine.state.worker_repos = ("backend",)
    task = StoryTask(story_key=KEY, epic=1)
    with pytest.raises(RunPaused, match="reserved backend"):
        engine._prepare_repos(task)
    assert not task.code_repos and not code_worktrees(siblings, "frontend")

    engine.state.worker_repos = ("frontend",)
    engine._prepare_repos(task)
    assert set(task.code_repos) == {"frontend"}


def test_a_second_run_cannot_enter_the_workspace(siblings, project):
    assign(project)
    engine = build(siblings, project, [])
    with file_lock(siblings / ".bmad-loop" / "workspace.lock", blocking=False):
        summary = engine.run()
    assert summary.paused and "another run is active" in str(summary.paused_reason)


@pytest.mark.parametrize("composed", [True, False])
def test_a_detached_worker_keeps_its_workspace_after_coordinator_exit(siblings, project, composed):
    assign(project)
    engine = build(siblings, project, [])
    worker = runs.run_dir_for(siblings, "detached")
    if composed:
        save_state(worker, replace(engine.state, run_id="detached", worker_of="owner"))
        runs.write_pid(worker)
    else:
        # The coordinator saved the launch but died before recording its pid.
        owner = replace(engine.state, run_id="owner", source="tickets")
        owner.workers = {"1.1": {"run_id": "detached", "state": "running", "pid": 0}}
        save_state(runs.run_dir_for(siblings, "owner"), owner)

    summary = engine.run()
    assert summary.paused and "owner" in str(summary.paused_reason)
    assert not engine.state.tasks

    # The owning coordinator must be able to resume and readopt its own worker.
    owner_engine = build(siblings, project, [], state=replace(engine.state, run_id="owner"))
    owner_engine.run_dir = runs.run_dir_for(siblings, "owner")
    with owner_engine._workspace_claim():
        assert not owner_engine._workspace_busy

    # Once the worker has composed and exited, another run can enter again.
    if composed:
        (worker / runs.PID_FILE).unlink()
    else:
        save_state(worker, replace(engine.state, run_id="detached", worker_of="owner"))
    with engine._workspace_claim():
        assert not engine._workspace_busy


# ------------------------------------------------------- rejected attempts


def reject(project):
    """A dev session whose work is rejected non-fixably, after editing the backend."""

    def effect(spec):
        checkout = Path(checkouts_of(spec)["backend"]["checkout"])
        (checkout / "src.txt").write_text("rejected\n")
        (checkout / "new.txt").write_text("rejected\n")
        return wt_bad_dev(project, KEY)(spec)

    return effect


def parked(siblings, name: str) -> list[str]:
    out = git(siblings / name, "for-each-ref", "--format=%(refname)", "refs/attempt-preserve-dirty")
    return out.split()


def test_a_retry_starts_from_the_base_with_the_attempt_parked(siblings, project):
    assign(project)
    seen: list[str] = []

    def retry(spec):
        checkout = Path(checkouts_of(spec)["backend"]["checkout"])
        seen.append((checkout / "src.txt").read_text())
        assert not (checkout / "new.txt").exists()
        return dev(project, *PAIR)(spec)

    script = [reject(project), retry, wt_review_effect(project, KEY, True)]
    engine = build(siblings, project, script)
    assert engine.run().done == 1
    assert len(seen) == 1 and "rejected" not in seen[0]
    (ref,) = parked(siblings, "backend")
    assert git(siblings / "backend", "show", f"{ref}:new.txt").strip() == "rejected"
    assert not (siblings / "backend" / "new.txt").exists()


@pytest.mark.parametrize("keep", [True, False])
def test_a_deferred_story_closes_its_code_worktrees(siblings, project, keep):
    assign(project)
    before = head(siblings, "backend")
    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1), keep_failed=keep)
    engine = build(siblings, project, [reject(project)], pol=pol)
    assert engine.run().deferred == 1
    assert head(siblings, "backend") == before
    patch = engine.run_dir / "failed" / KEY / "backend.patch"
    assert "+rejected" in patch.read_text()
    assert bool(code_worktrees(siblings, "backend")) is keep
    if not keep:
        assert parked(siblings, "backend")


@pytest.mark.parametrize("fixed", [True, False])
def test_a_kept_deferral_can_be_reverified(siblings, project, fixed):
    """`resolve --reverify` judges the kept checkouts again: they land, or the item is
    deferred a second time with its patches rewritten."""
    assign(project)
    limits = policy.LimitsPolicy(max_dev_attempts=1)
    failing = f'[workspace.verify]\nbackend = ["{_FAIL}"]\n'
    engine = build(
        siblings, project, [dev(project, *PAIR)], pol=workspace_policy(failing, limits=limits)
    )
    assert engine.run().deferred == 1
    patch = engine.run_dir / "failed" / KEY / "backend.patch"
    patch.unlink()
    state = load_state(engine.run_dir)  # as if another item had paused the run
    state.finished = False
    state.record_pause("another item", PAUSE_ESCALATION, None)
    save_state(engine.run_dir, state)
    install_bmad_config(project)
    runs.rearm_for_reverify(engine.run_dir, KEY, project_root=siblings, explicit_story=True)
    pol = workspace_policy(CHECKS if fixed else failing, limits=limits)
    script = [wt_review_effect(project, KEY, True)] if fixed else []
    summary = resume(siblings, project, engine, script, pol=pol).run()
    if fixed:
        assert summary.done == 1 and content(siblings, "backend") == "backend change\n"
    else:
        assert summary.deferred == 1 and patch.exists(), str(summary)


@pytest.mark.parametrize("rollback", [False, True])
def test_an_in_place_deferral_follows_the_rollback_setting(siblings, project, rollback):
    assign(project)
    before = content(siblings, "backend")
    pol = workspace_policy(
        limits=policy.LimitsPolicy(max_dev_attempts=1),
        isolation="none",
        rollback_on_failure=rollback,
    )
    engine = build(siblings, project, [reject(project)], pol=pol)
    summary = engine.run()
    if rollback:
        assert summary.deferred == 1 and content(siblings, "backend") == before
        assert parked(siblings, "backend")
    else:
        assert summary.paused and "rollback_on_failure" in str(summary.paused_reason)
        assert content(siblings, "backend") == "rejected\n"


def test_a_restart_after_a_crash_recuts_the_code_checkouts(siblings, project):
    assign(project)

    def die(spec):
        checkout = Path(checkouts_of(spec)["backend"]["checkout"])
        (checkout / "src.txt").write_text("half done\n")
        raise RuntimeError("host died")

    engine = build(siblings, project, [die])
    assert engine.run().crashed
    script = [dev(project, *PAIR), wt_review_effect(project, KEY, True)]
    assert resume(siblings, project, engine, script).run().done == 1
    assert content(siblings, "backend") == "backend change\n"
    (ref,) = parked(siblings, "backend")
    assert "half done" in git(siblings / "backend", "show", f"{ref}:src.txt")


# -------------------------------------------------- integration and recovery


def interrupt_merge(monkeypatch, target: Path, exc: Exception, *, after: bool = False):
    """Fail the merge into ``target`` itself (candidates merge elsewhere), either
    instead of it or once Git has moved the branch."""
    real = verify.merge_branch

    def merge(repo, branch, **kwargs):
        if repo != target:
            return real(repo, branch, **kwargs)
        if after:
            real(repo, branch, **kwargs)
        raise exc

    monkeypatch.setattr(verify, "merge_branch", merge)


@pytest.mark.parametrize("failing", ["frontend", "sandbox"])
def test_a_partial_merge_pauses_and_resume_lands_only_the_rest(
    siblings, project, failing, monkeypatch
):
    assign(project)
    engine = build(siblings, project, [dev(project, *PAIR), wt_review_effect(project, KEY, True)])
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / failing, verify.MergePreflightError("forced"))
        summary = engine.run()
    assert summary.paused and "bmad-loop resume" in str(summary.paused_reason)
    landed = head(siblings, "backend")
    assert content(siblings, "backend") == "backend change\n"
    assert "ready-for-dev" in project.sprint_status.read_text()

    summary = resume(siblings, project, engine).run()  # no session is left to run
    assert summary.done == 1 and not summary.paused, str(summary)
    assert head(siblings, "backend") == landed
    assert content(siblings, "frontend") == "frontend change\n"
    assert "done" in project.sprint_status.read_text()
    assert not code_worktrees(siblings, "frontend")


@pytest.mark.parametrize("after", [False, True], ids=["before-merge", "after-merge"])
@pytest.mark.parametrize("strategy,commits", [("merge", 2), ("squash", 1)])
def test_a_crash_around_a_merge_never_lands_it_twice(
    siblings, project, after, strategy, commits, monkeypatch
):
    """A squash leaves no ancestry to the item's own commit, so only the recorded
    intent proves that one landed."""
    assign(project)
    engine = build(
        siblings,
        project,
        [dev(project, *PAIR), wt_review_effect(project, KEY, True)],
        pol=workspace_policy(merge_strategy=strategy),
    )
    base = head(siblings, "backend")
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / "backend", RuntimeError("host died"), after=after)
        assert engine.run().crashed
    assert not load_state(engine.run_dir).tasks[KEY].code_repos["backend"].get("landed")
    assert (head(siblings, "backend") != base) is after
    assert resume(siblings, project, engine).run().done == 1
    # a merge adds the item's commit and its merge commit, a squash one commit
    assert len(verify.commits_above(siblings / "backend", base)) == commits


def test_an_operator_commit_after_a_landed_merge_does_not_block_resume(
    siblings, project, monkeypatch
):
    assign(project)
    engine = build(siblings, project, [dev(project, *PAIR), wt_review_effect(project, KEY, True)])
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / "frontend", verify.MergePreflightError("forced"))
        assert engine.run().paused
    git(siblings / "backend", "commit", "--allow-empty", "-qm", "operator")
    assert resume(siblings, project, engine).run().done == 1


def test_a_rewritten_target_pauses_instead_of_guessing(siblings, project, monkeypatch):
    assign(project)
    engine = build(siblings, project, [dev(project, *PAIR), wt_review_effect(project, KEY, True)])
    base = head(siblings, "backend")
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / "frontend", verify.MergePreflightError("forced"))
        assert engine.run().paused
    git(siblings / "backend", "reset", "-q", "--hard", base)
    summary = resume(siblings, project, engine).run()
    assert summary.paused and "no longer contains" in str(summary.paused_reason)


def move_target(siblings, name: str, rel: str = "other.txt"):
    def move(_checkouts):
        (siblings / name / rel).write_text("operator\n")
        git(siblings / name, "add", "-A")
        git(siblings / name, "commit", "-qm", "operator")

    return move


@contextlib.contextmanager
def once_committed(action):
    """Run ``action`` when the item's code is committed: every session has ended and
    nothing has landed, which is when an operator's own commits get in the way."""
    real = multirepo.finalize

    def finalize(*args, **kwargs):
        real(*args, **kwargs)
        action()

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(multirepo, "finalize", finalize)
        yield


def absent(rel: str) -> str:
    """A verify command, quoted for TOML, that fails while ``rel`` exists in its cwd."""
    return json.dumps(
        f'"{sys.executable}" -c "import os, sys; sys.exit(os.path.exists(\'{rel}\'))"'
    )


def operator_commits(repo: Path, rel: str = "other.txt") -> None:
    (repo / rel).write_text("operator\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "operator")


def landing(siblings, project, extra: str = CHECKS, **scm) -> Engine:
    script = [dev(project, *PAIR), wt_review_effect(project, KEY, True)]
    return build(siblings, project, script, pol=workspace_policy(extra, **scm))


def recorded(engine) -> dict[str, dict[str, str]]:
    return load_state(engine.run_dir).tasks[KEY].code_repos


def test_a_conflict_is_finished_by_hand_and_resumed(siblings, project):
    assign(project)
    engine = landing(siblings, project)
    frontend = siblings / "frontend"
    with once_committed(lambda: operator_commits(frontend, "src.txt")):
        summary = engine.run()
    assert summary.paused and "does not merge into" in str(summary.paused_reason)
    assert content(siblings, "frontend") == "operator\n"
    branch = recorded(engine)["frontend"]["branch"]
    git(frontend, "merge", "-q", "-X", "theirs", "-m", "by hand", branch)
    by_hand = head(siblings, "frontend")
    assert resume(siblings, project, engine).run().done == 1
    assert head(siblings, "frontend") == by_hand


@pytest.mark.parametrize("repos", ["[frontend]", "[backend, frontend]"])
def test_a_hand_merged_result_is_checked_before_the_item_is_done(siblings, project, repos):
    assign(project, repos)
    engine = landing(siblings, project, f"[workspace.verify]\nfrontend = [{absent('wrong.txt')}]\n")
    frontend = siblings / "frontend"
    with once_committed(lambda: operator_commits(frontend, "src.txt")):
        assert engine.run().paused
    branch = recorded(engine)["frontend"]["branch"]
    git(frontend, "merge", "-q", "-X", "theirs", "-m", "by hand", branch)
    operator_commits(frontend, "wrong.txt")

    engine = resume(siblings, project, engine)
    summary = engine.run()
    assert summary.paused and "the merged code failed" in str(summary.paused_reason)
    assert "landed" not in recorded(engine)["frontend"]
    assert "done" not in project.sprint_status.read_text()

    git(frontend, "rm", "-q", "wrong.txt")
    git(frontend, "commit", "-qm", "repaired")
    assert resume(siblings, project, engine).run().done == 1


@pytest.mark.parametrize(
    "mode,moved,checked",
    [("if-moved", True, True), ("if-moved", False, False), ("always", False, True)],
)
def test_the_merged_code_is_rechecked_when_it_differs(siblings, project, mode, moved, checked):
    assign(project)
    engine = landing(siblings, project, verify_candidate=mode)
    with once_committed(lambda: operator_commits(siblings / "frontend") if moved else None):
        assert engine.run().done == 1
    assert bool(candidate_checks(engine)) is checked


def candidate_checks(engine) -> list[str]:
    results = rows(engine, "verify-command-result")
    return [r["command"] for r in results if r["verification_stage"] == "candidate"]


def test_a_failing_recheck_blocks_every_merge(siblings, project):
    assign(project)
    # passes on the item's own checkouts, fails once the operator's file is merged in
    extra = f"[workspace.verify]\nfrontend = [{absent('other.txt')}]\n"
    engine = landing(siblings, project, extra)
    backend = head(siblings, "backend")
    with once_committed(lambda: operator_commits(siblings / "frontend")):
        summary = engine.run()
    assert summary.paused and "the merged code failed" in str(summary.paused_reason)
    assert head(siblings, "backend") == backend


def test_a_hook_that_rewrites_the_merge_triggers_the_checks(siblings, project):
    """The target never moved, but the squash commit is not what was verified."""
    assign(project)
    extra = f"[workspace.verify]\nbackend = [{absent('generated.txt')}]\n"
    engine = landing(siblings, project, extra, merge_strategy="squash")
    before = head(siblings, "backend")
    hook = siblings / "backend" / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)

    def install_hook():
        hook.write_text("#!/bin/sh\necho x > generated.txt\ngit add generated.txt\n")
        hook.chmod(0o755)

    with once_committed(install_hook):
        summary = engine.run()
    assert summary.paused and "the merged code failed" in str(summary.paused_reason)
    assert head(siblings, "backend") == before


def test_a_moved_target_is_rechecked_even_with_the_same_content(siblings, project):
    assign(project)
    engine = landing(siblings, project)
    frontend = siblings / "frontend"
    with once_committed(lambda: git(frontend, "commit", "--allow-empty", "-qm", "operator")):
        assert engine.run().done == 1
    assert candidate_checks(engine)


def python_check(code: str) -> str:
    """A verify command running ``code``, quoted for TOML."""
    return json.dumps(f'"{sys.executable}" -c "{code}"')


@pytest.mark.parametrize(
    "code,named",
    [
        ("open('src.txt', 'a').write('generated')", "src.txt"),
        ("import subprocess as s; s.run(['git', 'commit', '--allow-empty', '-qm', 'x'])", "commit"),
        ("open('report.txt', 'w').write('build output')", None),
    ],
    ids=["edits", "commits", "leaves-output"],
)
def test_a_check_that_changes_what_it_checks_blocks_every_merge(siblings, project, code, named):
    """What passed is then not what would land. Output Git does not track is fine."""
    assign(project)
    extra = f"[workspace.verify]\nfrontend = [{python_check(code)}]\n"
    engine = landing(siblings, project, extra, verify_candidate="always")
    before = {name: head(siblings, name) for name in PAIR}
    with only_on_candidates():
        summary = engine.run()
    if named is None:
        assert summary.done == 1, str(summary)
        return
    assert summary.paused, str(summary)
    assert "frontend: the checks passed" in str(summary.paused_reason)
    assert named in str(summary.paused_reason)
    assert {name: head(siblings, name) for name in PAIR} == before
    assert "intent" not in recorded(engine)["frontend"]


@contextlib.contextmanager
def only_on_candidates():
    """Skip the item's own checks, so a command that edits files meets only the merge."""
    real = multirepo.commands

    def commands(pol, records):
        if any("code-candidates" in record["active"] for record in records.values()):
            return real(pol, records)
        return []

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(multirepo, "commands", commands)
        yield


def test_every_lock_of_a_landing_is_taken_in_one_order(siblings, project, monkeypatch):
    """Another workspace may hold the same repositories with the roles swapped, so the
    documents cannot simply come first."""
    assign(project)
    order: list[str] = []
    real = integrationlock.integration_lock

    def lock(repo, **kwargs):
        order.append(str(verify.git_common_dir(repo)))
        return real(repo, **kwargs)

    monkeypatch.setattr(integrationlock, "integration_lock", lock)
    assert landing(siblings, project).run().done == 1
    held = [str(siblings / name / ".git") for name in ("backend", "frontend", "sandbox")]
    assert order[:3] == held, order


def test_landing_never_moves_a_branch_it_was_not_given(siblings, project, monkeypatch):
    assign(project)
    engine = landing(siblings, project, verify_candidate="always")
    backend = siblings / "backend"
    before = head(siblings, "backend")
    real = multirepo.commands

    def switch_then_check(pol, records):
        if any("code-candidates" in record["active"] for record in records.values()):
            git(backend, "switch", "-q", "-c", "elsewhere")
        return real(pol, records)

    monkeypatch.setattr(multirepo, "commands", switch_then_check)
    summary = engine.run()
    assert summary.paused and "must be clean, on main" in str(summary.paused_reason)
    assert verify.ref_revision(backend, "refs/heads/elsewhere") == before
    assert verify.ref_revision(backend, "refs/heads/main") == before


def test_a_hard_stop_during_the_recheck_is_a_stop_not_a_failure(siblings, project, monkeypatch):
    assign(project)
    engine = landing(siblings, project, verify_candidate="always")
    real = multirepo.commands

    def stopped(pol, records):
        results = real(pol, records)
        if any("code-candidates" in record["active"] for record in records.values()):
            return [replace(results[0], returncode=-9, interrupted=True)]
        return results

    monkeypatch.setattr(multirepo, "commands", stopped)
    summary = engine.run()
    assert load_state(engine.run_dir).stopped and not summary.paused, str(summary)


def test_a_documents_conflict_is_found_before_any_code_lands(siblings, project):
    assign(project)
    engine = landing(siblings, project)
    before = {name: head(siblings, name) for name in PAIR}
    docs = project.project
    spec = (project.implementation_artifacts / f"spec-{KEY}.md").relative_to(docs).as_posix()
    seen: list[dict[str, str]] = []
    emit = engine._emit

    def watch(stage, *args, **kwargs):
        if stage == "pre_merge":
            seen.append({name: head(siblings, name) for name in PAIR})
        return emit(stage, *args, **kwargs)

    engine._emit = watch
    with once_committed(lambda: operator_commits(docs, spec)):
        summary = engine.run()
    assert summary.paused and "bmad-loop resume" in str(summary.paused_reason)
    assert {name: head(siblings, name) for name in PAIR} == before
    assert seen == [before]  # the hook runs ahead of the code landing

    git(
        docs,
        "merge",
        "-q",
        "-X",
        "theirs",
        "-m",
        "by hand",
        load_state(engine.run_dir).tasks[KEY].branch,
    )
    summary = resume(siblings, project, engine).run()
    assert summary.done == 1, str(summary)
    assert content(siblings, "backend") == "backend change\n"
    assert "done" in project.sprint_status.read_text()


def test_dirt_in_the_documents_checkout_is_found_before_any_code_lands(siblings, project):
    assign(project)
    engine = landing(siblings, project)
    before = head(siblings, "backend")
    docs = project.project

    def stage_unrelated():
        (docs / "src.txt").write_text("operator\n")
        git(docs, "add", "src.txt")

    with once_committed(stage_unrelated):
        summary = engine.run()
    assert summary.paused and head(siblings, "backend") == before
    git(docs, "commit", "-qm", "operator")
    assert resume(siblings, project, engine).run().done == 1


def test_a_park_that_owes_only_operator_actions_finishes(siblings, project):
    assign(project)

    def park(spec):
        result = wt_dev_effect(
            project,
            KEY,
            write_src=False,
            final_status="awaiting-operator",
            operator_actions=["publish the DNS record"],
        )(spec)
        result.result_json["park_asserted"] = True  # what lets a park change no code
        return result

    before = head(siblings, "backend")
    engine = build(siblings, project, [park])
    summary = engine.run()
    assert not summary.paused and summary.awaiting_operator == 1, str(summary)
    assert head(siblings, "backend") == before
    assert "awaiting-operator" in project.sprint_status.read_text()


@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.parametrize("failing", PAIR)
def test_an_interrupted_deferral_is_closed_by_the_resume(
    siblings, project, keep, failing, monkeypatch
):
    """Whichever repository it stopped at, the rest is closed and none of it twice."""
    assign(project)
    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1), keep_failed=keep)
    engine = build(siblings, project, [reject(project)], pol=pol)
    patch = engine.run_dir / "failed" / KEY / "backend.patch"
    real = verify.capture_diff

    def full_disk(repo, *args, **kwargs):
        if kwargs.get("max_file_bytes") and repo.name == failing:
            raise OSError("disk full")
        return real(repo, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(verify, "capture_diff", full_disk)
        summary = engine.run()
    assert summary.paused and "disk full" in str(summary.paused_reason)
    assert patch.exists() is (failing == "frontend")

    engine = resume(siblings, project, engine)
    assert not engine.run().paused
    assert "+rejected" in patch.read_text()
    assert bool(code_worktrees(siblings, "backend")) is keep
    assert [r["repo"] for r in rows(engine, "workspace-closed")] == ["backend", "frontend"]


def test_a_branch_that_could_not_be_deleted_is_deleted_by_the_resume(
    siblings, project, monkeypatch
):
    assign(project)

    def commit_then_reject(spec):
        result = reject(project)(spec)
        checkout = Path(checkouts_of(spec)["backend"]["checkout"])
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "attempt")
        return result

    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1), keep_failed=False)
    engine = build(siblings, project, [commit_then_reject], pol=pol)
    real = verify.delete_branch

    def locked(repo, *args, **kwargs):
        if repo.name == "backend":
            raise verify.GitError("ref is locked")
        return real(repo, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(verify, "delete_branch", locked)
        summary = engine.run()
    assert summary.paused and "ref is locked" in str(summary.paused_reason)
    branch = recorded(engine)["backend"]["branch"]
    assert not code_worktrees(siblings, "backend")

    engine = resume(siblings, project, engine)
    assert not engine.run().paused
    assert not verify.branch_exists(siblings / "backend", branch)
    assert len(parked(siblings, "backend")) == 1  # the attempt was saved the first time


@pytest.mark.parametrize("close", ["restart", "deferral"])
@pytest.mark.parametrize("how", ["git", "rm"])
def test_commits_outlive_a_worktree_removed_by_hand(siblings, project, close, how, tmp_path):
    """Git keeps listing a worktree whose folder was just deleted, and refuses to
    delete a branch it thinks is still checked out there."""
    from test_coordinator_io import _add_submodule

    assign(project)
    engine = landing(siblings, project, keep_failed=False)
    with once_committed(lambda: operator_commits(siblings / "frontend", "src.txt")):
        assert engine.run().paused
    task = engine.state.tasks[KEY]
    record = task.code_repos["backend"]
    if how == "git":
        git(siblings / "backend", "worktree", "remove", "--force", record["active"])
    else:
        _add_submodule(Path(record["active"]), tmp_path)
        shutil.rmtree(record["active"])
    if close == "restart":
        multirepo.restart(engine.policy, task, "test", engine.journal, engine._save)
    else:
        multirepo.discard(engine._worktree_flow, task)
    assert not verify.branch_exists(siblings / "backend", record["branch"])
    (ref,) = parked(siblings, "backend")
    assert verify.ref_revision(siblings / "backend", ref) == record["commit"]
    assert ref in [r["snapshot_ref"] for r in rows(engine, "workspace-attempt-parked")]
    lost = [r["error"] for r in rows(engine, "worktree-teardown-degraded")]
    assert any("vendor/sub" in line for line in lost) is (how == "rm"), lost


def test_a_deleted_merge_folder_is_composed_again(siblings, project):
    """The folder a failed check points at is the operator's to look at, and to delete."""
    assign(project)
    engine = landing(siblings, project, f"[workspace.verify]\nfrontend = [{absent('other.txt')}]\n")
    frontend = siblings / "frontend"
    with once_committed(lambda: operator_commits(frontend)):
        assert engine.run().paused
    shutil.rmtree(engine.run_dir / multirepo.CANDIDATES_DIRNAME)
    git(frontend, "rm", "-q", "other.txt")
    git(frontend, "commit", "-qm", "repaired")
    summary = resume(siblings, project, engine).run()
    assert summary.done == 1, str(summary)


def test_a_failed_documents_commit_is_all_a_resume_retries(siblings, project, monkeypatch):
    assign(project)
    engine = build(siblings, project, [dev(project, *PAIR), wt_review_effect(project, KEY, True)])
    real = verify.finalize_commit

    def finalize(repo, *args, **kwargs):
        if repo.name in PAIR:
            return real(repo, *args, **kwargs)
        raise verify.GitError("documents hook refused")

    with monkeypatch.context() as patched:
        patched.setattr(verify, "finalize_commit", finalize)
        summary = engine.run()
    assert summary.paused and "documents hook refused" in str(summary.paused_reason)
    recorded = load_state(engine.run_dir).tasks[KEY].code_repos
    commits = {name: record["commit"] for name, record in recorded.items()}

    resumed = resume(siblings, project, engine)
    assert resumed.run().done == 1
    records = resumed.state.tasks[KEY].code_repos
    assert {name: record["commit"] for name, record in records.items()} == commits


# -------------------------------------------------------------- escalations


def escalate(project):
    """A dev session that finishes its edits, then stops on a question."""

    def effect(spec):
        result = dev(project, *PAIR, text="before the question")(spec)
        result.result_json["escalations"] = [
            {"type": "gap", "severity": "CRITICAL", "detail": "which login?"}
        ]
        return result

    return effect


@pytest.mark.parametrize("isolation", ["worktree", "none"])
def test_a_resolved_escalation_is_redriven_from_the_base(siblings, project, isolation):
    assign(project)
    pol = workspace_policy(isolation=isolation)
    engine = build(siblings, project, [escalate(project)], pol=pol)
    assert engine.run().escalated == 1
    runs.rearm_escalation(engine.run_dir, KEY, isolated_redrive=True, resolution_recorded=True)
    script = [dev(project, *PAIR), wt_review_effect(project, KEY, True)]
    summary = resume(siblings, project, engine, script).run()
    assert summary.done == 1, str(summary)
    assert content(siblings, "backend") == "backend change\n"
    assert parked(siblings, "backend") and parked(siblings, "frontend")


@pytest.mark.parametrize("attempt_commits", [False, True])
@pytest.mark.parametrize("fix", [True, False])
def test_an_in_place_redrive_keeps_what_the_operator_committed(
    siblings, project, attempt_commits, fix
):
    """In place, the rejected attempt and the operator's fix share one checkout. The
    attempt goes; a commit made after it stopped is what the re-drive builds on."""
    assign(project)
    backend = siblings / "backend"
    base = head(siblings, "backend")

    def attempt(spec):
        result = escalate(project)(spec)
        if attempt_commits:
            git(backend, "commit", "-qam", "attempt")
        return result

    pol = workspace_policy(isolation="none")
    engine = build(siblings, project, [attempt], pol=pol)
    assert engine.run().escalated == 1
    tip = head(siblings, "backend")
    if fix:
        (backend / "fix.txt").write_text("needed first\n")
        git(backend, "add", "fix.txt")
        git(backend, "commit", "-qm", "operator fix")
    runs.rearm_escalation(engine.run_dir, KEY, isolated_redrive=True, resolution_recorded=True)
    script = [dev(project, *PAIR), wt_review_effect(project, KEY, True)]
    engine = resume(siblings, project, engine, script)
    summary = engine.run()
    if (
        fix and attempt_commits
    ):  # the fix stands on the rejected commit: only its author can move it
        assert summary.paused and "top of the rejected attempt" in str(summary.paused_reason)
        assert (backend / "fix.txt").exists()
        git(backend, "rebase", "-q", "--onto", base, tip)
        engine = resume(siblings, project, engine, script)
        summary = engine.run()
    assert summary.done == 1, str(summary)
    assert (backend / "fix.txt").exists() is fix
    assert content(siblings, "backend") == "backend change\n"
    subjects = git(backend, "log", "--format=%s", f"{base}..HEAD")
    assert ("operator fix" in subjects) is fix and "attempt" not in subjects.split("\n")
    assert parked(siblings, "backend") or (fix and attempt_commits)


def test_an_in_place_fix_must_drop_even_earlier_attempt_commits(siblings):
    repo = siblings / "backend"
    base = verify.rev_parse_head(repo)
    git(repo, "commit", "--allow-empty", "-qm", "first rejected commit")
    git(repo, "commit", "--allow-empty", "-qm", "last rejected commit")
    tip = verify.rev_parse_head(repo)
    record = {"repo": str(repo), "base": base, "tip": tip}
    git(repo, "reset", "--hard", "HEAD~1")
    operator_commits(repo)
    with pytest.raises(multirepo.WorkspaceError, match="top of the rejected attempt"):
        multirepo._keep_fixes("backend", record)
    assert record["base"] == base
    git(repo, "rebase", "-q", "--onto", base, tip)
    multirepo._keep_fixes("backend", record)
    assert record["base"] == verify.rev_parse_head(repo)
    assert verify.commits_above(repo, base) == [record["base"]]


def test_an_accepted_fix_becomes_the_baseline_while_a_sibling_pauses(siblings):
    backend, frontend = (siblings / name for name in PAIR)
    pol = workspace_policy(isolation="none")
    task = StoryTask(story_key=KEY, epic=1, rearmed=True)
    run_dir = siblings / ".bmad-loop" / "runs" / "test-run"
    journal = Journal(run_dir)
    multirepo.prepare(siblings, run_dir, pol, task, PAIR, lambda: None, lambda *_: None)
    for name, record in task.code_repos.items():
        git(siblings / name, "commit", "--allow-empty", "-qm", "rejected")
        record["commit"] = head(siblings, name)
    first, second = (task.code_repos[name] for name in PAIR)
    git(backend, "reset", "--hard", first["base"])
    operator_commits(backend)
    operator_commits(frontend)
    with pytest.raises(multirepo.WorkspaceError, match="frontend:"):
        multirepo.restart(pol, task, "test-run", journal, lambda: None)
    assert first["base"] == first.get("tip") == verify.rev_parse_head(backend)
    assert "commit" not in first
    operator_commits(backend, "another.txt")
    git(frontend, "rebase", "-q", "--onto", second["base"], second["commit"])
    multirepo.restart(pol, task, "test-run", journal, lambda: None)
    assert (backend / "another.txt").exists() and (frontend / "other.txt").exists()


def test_an_in_place_redrive_never_keeps_the_loops_own_commit(siblings, project, monkeypatch):
    """The item was committed after its last session, so that commit is the attempt too."""
    assign(project)
    backend, base = siblings / "backend", head(siblings, "backend")
    engine = landing(siblings, project, isolation="none")
    real = verify.finalize_commit

    def finalize(repo, *args, **kwargs):
        if repo.name in PAIR:
            return real(repo, *args, **kwargs)
        raise verify.GitError("documents hook refused")

    monkeypatch.setattr(verify, "finalize_commit", finalize)
    assert engine.run().paused
    task = engine.state.tasks[KEY]
    assert head(siblings, "backend") == task.code_repos["backend"]["commit"] != base
    task.rearmed = True
    multirepo.restart(engine.policy, task, "test", engine.journal, engine._save)
    assert head(siblings, "backend") == base and parked(siblings, "backend")
    assert verify.worktree_clean(backend)


def test_an_adopted_escalation_lands_the_kept_code(siblings, project):
    assign(project)
    engine = build(siblings, project, [escalate(project)])
    assert engine.run().escalated == 1
    runs.adopt_escalated_branch(engine.run_dir, KEY)
    summary = resume(siblings, project, engine).run()
    assert summary.done == 1, str(summary)
    assert content(siblings, "backend") == "backend before the question\n"


# ------------------------------------------------------------------ tickets


def test_a_ticket_lands_in_its_repos(project_v7, _project_template):
    from test_tickets_engine import _builds, _MountTree, _policy, _tree, ticket_row

    from bmad_loop.tickets_engine import TicketsEngine

    main = project_v7.project
    parent = main.parent
    for name in (*PAIR, "mobile"):
        copy_project(_project_template, parent / name)
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    folder = ticketlayout.epic_folder(project_v7.initiative_folder, tree.finds["1.1"].row.epic)
    breakdown = ticketlayout.breakdown_dir(folder) / "tickets.toml"
    breakdown.write_text(
        breakdown.read_text().replace("[[entry]]", '[[entry]]\nrepos=["backend","frontend"]', 1)
    )
    git(main, "add", "-A")
    git(main, "commit", "-qm", "map")
    run_dir = parent / ".bmad-loop" / "runs" / "ticket"
    state = RunState(
        run_id="ticket",
        project=str(parent),
        repo_root=str(main),
        started_at="now",
        initiative=project_v7.initiative,
        initiative_folder=str(project_v7.initiative_folder),
    )

    def ticket_dev(spec):
        checkout = Path(checkouts_of(spec)["frontend"]["checkout"])
        (checkout / "src.txt").write_text("ticket\n")
        return _builds(project_v7, tree, plan)(spec)

    engine = TicketsEngine(
        paths=bmadconfig.load_paths(main, want_tickets=True),
        policy=replace(
            _policy(), workspace=workspace(), scm=policy.ScmPolicy(isolation="worktree")
        ),
        adapter=MockAdapter([ticket_dev]),
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        max_stories=1,
        ticket_tree_factory=lambda root, pin, folder=None: (
            tree if root == main else _MountTree(tree, main, root)
        ),
    )
    summary = engine.run()
    assert summary.done == 1, str(summary)
    assert content(parent, "frontend") == "ticket\n"
    assert state.tasks["1.1"].code_repos["backend"]["commit"] == head(parent, "backend")
    assert "done" in plan.read_text()


def test_reservations_are_rebuilt_from_run_state(siblings, project):
    """A ticket holds its repositories from dispatch until it has landed, and one
    whose repositories were never recorded holds them all."""
    from bmad_loop.tickets_engine import TicketsEngine

    state = RunState(run_id="test", project=str(siblings), started_at="now")
    state.tasks = {
        "1.1": StoryTask(story_key="1.1", epic=0, reserved_repos=("backend",)),
        "1.2": StoryTask(story_key="1.2", epic=0, reserved_repos=("mobile",)),
        "1.3": StoryTask(story_key="1.3", epic=0),
    }
    engine = TicketsEngine.__new__(TicketsEngine)
    engine.policy, engine.state = workspace_policy(), state
    assert engine._reserved_repos() == frozenset()
    state.integration_queue = ["1.1"]  # finished coding, not merged
    assert engine._reserved_repos() == {"backend"}
    state.recut_pending = ["1.2"]
    assert engine._reserved_repos() == {"backend", "mobile"}
    state.recut_pending = ["1.3"]
    assert engine._reserved_repos() == {"backend", "frontend", "mobile"}


@pytest.fixture
def no_pid_probe(monkeypatch):
    """The fake spawner's pids are made up, so one may belong to a real process here."""
    monkeypatch.setattr("bmad_loop.coordinator_io._recorded_pid_alive", lambda pid, identity: False)


class ParallelTickets:
    """A coordinator over three tickets: 1.1 needs backend and frontend, 1.2 the
    backend, 1.3 mobile. Workers are played out by `finish`: real worktrees and real
    commits in every repository, as a worker run leaves them."""

    REPOS = {"1.1": PAIR, "1.2": ("backend",), "1.3": ("mobile",)}

    def __init__(self, layout, template) -> None:
        from test_coordinator_engine import FakeWorkerSpawner, _tree
        from test_tickets_engine import ticket_row

        self.layout, self.docs, self.parent = layout, layout.project, layout.project.parent
        for name in (*PAIR, "mobile"):
            copy_project(template, self.parent / name)
        self.tree = _tree(layout, ready_to_start=tuple(ticket_row(ref) for ref in self.REPOS))
        folder = ticketlayout.epic_folder(layout.initiative_folder, self.tree.finds["1.1"].row.epic)
        breakdown = ticketlayout.breakdown_dir(folder) / "tickets.toml"
        ids = {find.row.id: self.REPOS[ref] for ref, find in self.tree.finds.items()}
        breakdown.write_text(
            "".join(
                f"[[entry]]\nid = {json.dumps(i)}\nrepos = {json.dumps(list(repos))}\n\n"
                for i, repos in ids.items()
            )
        )
        git(self.docs, "add", "-A")
        git(self.docs, "commit", "-qm", "map")
        self.spawner = FakeWorkerSpawner()
        self.policy = workspace_policy("", max_parallel=2)

    def engine(self, on_tick, state=None):
        from test_coordinator_engine import Digest, TickClock
        from test_tickets_engine import _MountTree

        from bmad_loop import coordinator_flow
        from bmad_loop.tickets_engine import TicketsEngine

        run_dir = self.parent / ".bmad-loop" / "runs" / "test-run"
        state = state or RunState(
            run_id="test-run",
            project=str(self.parent),
            repo_root=str(self.docs),
            started_at="now",
            initiative=self.layout.initiative,
            initiative_folder=str(self.layout.initiative_folder),
            target_branch=verify.current_branch(self.docs),
        )
        engine = TicketsEngine(
            paths=bmadconfig.load_paths(self.docs, want_tickets=True),
            policy=self.policy,
            adapter=MockAdapter([]),
            run_dir=run_dir,
            journal=Journal(run_dir),
            state=state,
            ticket_tree_factory=lambda root, pin, folder=None: (
                self.tree if root == self.docs else _MountTree(self.tree, self.docs, root)
            ),
            worker_spawner=self.spawner,
            coordinator_sleep=TickClock(on_tick),
            digest_probe=Digest(state.trusted_config_digest),
        )
        runs.write_trusted_grants_digest(
            self.parent, state.run_id, coordinator_flow._live_grants_digest(self.parent)
        )
        return engine

    def finish(self, key: str) -> None:
        from bmad_loop import workerrun
        from bmad_loop.platform_util import root_identity_record
        from bmad_loop.workspace import unit_branch_name, unit_worktrees_dir

        req = self.spawner.request(key)
        assert req.project == self.parent
        coordinator = load_state(runs.run_dir_for(self.parent, req.parent_run_id))
        seed = workerrun.WorkerSeed.from_parent(
            coordinator, unit=key, base=req.base, slot=req.slot, slots=req.slots
        )
        assert seed.repos == self.REPOS[key]
        binding = coordinator.tasks[key].ticket
        worker_dir = runs.run_dir_for(self.parent, req.run_id)
        worker_dir.mkdir(parents=True, exist_ok=True)
        mount = unit_worktrees_dir(worker_dir) / key
        branch = unit_branch_name(req.run_id, key, "story", epic_segment=binding.epic_slug)
        verify.worktree_add(self.docs, mount, branch, base=req.base)
        (mount / f"unit-{key}.txt").write_text("built\n")
        git(mount, "add", "-A")
        git(mount, "commit", "-qm", f"build {key}")
        task = StoryTask(
            story_key=key,
            epic=0,
            phase=Phase.BUILT,
            commit_sha=verify.rev_parse_head(mount),
            branch=branch,
            worktree_path=str(mount),
            worktree_identity=root_identity_record(mount),
            baseline_commit=req.base,
            dispatch_base=req.base,
            ticket=binding,
        )
        journal = Journal(worker_dir)
        nothing = lambda *_: None  # noqa: E731
        multirepo.prepare(
            self.parent, worker_dir, self.policy, task, self.REPOS[key], nothing, nothing
        )
        for record in task.code_repos.values():
            (Path(record["active"]) / "src.txt").write_text(f"ticket {key}\n")
        multirepo.finalize(self.parent, self.policy, task, f"build {key}", nothing, journal)
        state = RunState(
            run_id=req.run_id,
            project=str(self.parent),
            repo_root=str(self.docs),
            started_at="now",
            initiative=coordinator.initiative,
            initiative_folder=coordinator.initiative_folder,
            source="tickets",
            story_filter=key,
            max_stories=1,
            target_branch=coordinator.target_branch,
            worker_of=req.parent_run_id,
            worker_slot=req.slot,
            worker_slots=req.slots,
            worker_base=req.base,
            finished=True,
            tasks={key: task},
        )
        save_state(worker_dir, state)
        workerrun.write_worker_outcome(worker_dir, workerrun.build_worker_outcome(state))
        self.spawner._dead.add(req.run_id)

    @property
    def spawned(self) -> list[str]:
        return [request.unit for request in self.spawner.requests]


def test_parallel_tickets_overlap_only_on_disjoint_repos(
    project_v7, _project_template, no_pid_probe
):
    tickets = ParallelTickets(project_v7, _project_template)

    def on_tick(n):
        if n == 2:
            assert tickets.spawned == ["1.1", "1.3"]
            tickets.finish("1.3")
        if n == 5:  # a slot is free, but 1.1 still holds the backend
            assert tickets.spawned == ["1.1", "1.3"]
            assert content(tickets.parent, "mobile") != "ticket 1.3\n"  # lands in order
            tickets.finish("1.1")
        if n == 8:
            assert tickets.spawned == ["1.1", "1.3", "1.2"]
            assert content(tickets.parent, "backend") == "ticket 1.1\n"
            tickets.finish("1.2")

    summary = tickets.engine(on_tick).run()
    assert summary.done == 3 and not summary.paused, str(summary)
    assert [content(tickets.parent, name) for name in (*PAIR, "mobile")] == [
        "ticket 1.2\n",
        "ticket 1.1\n",
        "ticket 1.3\n",
    ]
    assert not code_worktrees(tickets.parent, "backend")


def test_an_admission_round_reads_each_epic_once(
    project_v7, _project_template, no_pid_probe, monkeypatch
):
    tickets = ParallelTickets(project_v7, _project_template)
    reads: list[int] = []
    real = multirepo.tomllib.loads

    def counted(text):
        reads.append(ticks[-1])
        return real(text)

    ticks = [0]

    def on_tick(n):
        ticks.append(n)
        for key in tickets.spawner.running():
            tickets.finish(key)

    monkeypatch.setattr(multirepo.tomllib, "loads", counted)
    engine = tickets.engine(on_tick)
    epic = ticketlayout.breakdown_dir(project_v7.initiative_folder) / "epic-cart"
    round_reads: list[int] = []
    admit = engine._admit

    def one_round():
        before = len(reads)
        try:
            return admit()
        finally:
            round_reads.append(len(reads) - before)

    monkeypatch.setattr(engine, "_admit", one_round)
    assert epic.is_dir() and engine.run().done == 3
    assert max(round_reads) == 1, round_reads


def test_a_ticket_in_a_workspace_is_never_recut(project_v7, _project_template, no_pid_probe):
    """Its code is committed in repositories a re-cut would not start over, so an
    overlap in the documents pauses even when ``[parallel]`` allows re-cuts."""
    tickets = ParallelTickets(project_v7, _project_template)
    parallel = policy.ParallelPolicy(recut_attempts=2, recut_on=("conflict", "verify"))
    tickets.policy = replace(tickets.policy, parallel=parallel)

    def on_tick(n):
        if n == 2:
            (tickets.docs / "unit-1.1.txt").write_text("someone else's\n")
            git(tickets.docs, "add", "-A")
            git(tickets.docs, "commit", "-qm", "overlap")
            tickets.finish("1.1")
        if n == 4:
            tickets.finish("1.3")

    engine = tickets.engine(on_tick)
    summary = engine.run()
    assert summary.paused and "unit-1.1.txt" in str(summary.paused_reason), str(summary)
    state = load_state(engine.run_dir)
    assert not state.recut_pending and not state.tasks["1.1"].recut_count
    assert tickets.spawned == ["1.1", "1.3"]


def test_a_ticket_that_moved_after_it_was_judged_waits(project_v7, _project_template, no_pid_probe):
    """Its repositories were compared under its old epic. A renumbering before the
    dispatch makes the same ref another ticket, with repositories nobody compared."""
    tickets = ParallelTickets(project_v7, _project_template)
    judged = tickets.tree.finds["1.3"]
    folder = ticketlayout.epic_folder(project_v7.initiative_folder, "epic-late")
    folder.mkdir(parents=True)
    (folder / "tickets.toml").write_text(
        f'[[entry]]\nid = {json.dumps(judged.row.id)}\nrepos = ["backend"]\n'
    )
    git(tickets.docs, "add", "-A")
    git(tickets.docs, "commit", "-qm", "renumber")
    tickets.tree.finds["1.3"] = replace(judged, row=replace(judged.row, epic="epic-late"))

    def on_tick(n):
        if n == 3:
            assert tickets.spawned == ["1.1"]  # it would have shared the backend
            tickets.tree.finds["1.3"] = judged
        if n == 5:
            assert tickets.spawned == ["1.1", "1.3"]
        for key in tickets.spawner.running() if n > 5 else ():
            tickets.finish(key)

    engine = tickets.engine(on_tick)
    summary = engine.run()
    assert summary.done == 3, str(summary)
    held = [r for r in rows(engine, "admission-held") if r.get("cause") == "binding-moved"]
    assert [r["story_key"] for r in held] == ["1.3"]


def test_a_partial_merge_drains_the_other_workers_and_resumes_in_order(
    project_v7, _project_template, no_pid_probe, monkeypatch
):
    tickets = ParallelTickets(project_v7, _project_template)
    parent = tickets.parent

    def on_tick(n):
        if n == 2:
            tickets.finish("1.1")
        if n == 5:
            tickets.finish("1.3")

    engine = tickets.engine(on_tick)
    with monkeypatch.context() as patched:
        interrupt_merge(patched, parent / "frontend", verify.MergePreflightError("forced"))
        summary = engine.run()
    assert summary.paused and not summary.crashed, str(summary)
    landed = head(parent, "backend")
    assert content(parent, "backend") == "ticket 1.1\n"
    assert content(parent, "mobile") != "ticket 1.3\n"  # built, held behind 1.1
    assert tickets.spawned == ["1.1", "1.3"]  # 1.2 never took the backend
    state = load_state(engine.run_dir)
    assert {key: state.tasks[key].phase for key in ("1.1", "1.3")} == {
        "1.1": Phase.BUILT,
        "1.3": Phase.BUILT,
    }

    def resumed_tick(n):
        if tickets.spawner.running() == ["1.2"]:
            assert head(parent, "backend") == landed
            assert content(parent, "frontend") == "ticket 1.1\n"
            tickets.finish("1.2")

    state.clear_pause()
    summary = tickets.engine(resumed_tick, state=state).run()
    assert summary.done == 3 and not summary.paused, str(summary)
    assert content(parent, "mobile") == "ticket 1.3\n"
    assert tickets.spawned == ["1.1", "1.3", "1.2"]


# ---------------------------------------------------------------------- CLI


@pytest.mark.parametrize("apps", ["", APPS], ids=["flat", "grouped"])
def test_dry_run_and_validate_from_the_parent(siblings, project, capsys, apps):
    (siblings / ".bmad-loop" / "policy.toml").write_text(CONFIG + apps)
    install_bmad_config(project)
    commit_sprint(project, {KEY: "ready-for-dev"})
    assert cli.main(["run", "--project", str(siblings), "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert "isolation: worktree" in preview
    argv = ["validate", "--project", str(siblings), "--json"]
    findings = machine_json(argv, capsys, rc=1)["findings"]  # no skills are installed
    by_check = {f["check"]: f for f in findings}
    assert by_check["workspace.layout"]["severity"] == "ok"
    if apps:
        for layout in (preview, by_check["workspace.layout"]["message"]):
            assert "shop (backend=backend, frontend=frontend+mobile)" in layout
            assert "admin (backend=backend)" in layout
            assert "shared repositories: backend" in layout
    assert by_check["workspace.verify"]["severity"] == "warning"
    assert KEY in by_check["workspace.targets"]["message"]
    assert not (siblings / ".git").exists()


def test_run_and_resume_from_the_parent_folder(siblings, project, monkeypatch, capsys):
    """The whole launch path (gates, run composition, adapters aside): a partial
    merge, then `status` and `resume` as an operator would type them."""
    install_bmad_config(project)
    install_base_skills(project)
    assert cli.main(["init", "--project", str(siblings)]) == 0
    assign(project)
    script = [dev(project, *PAIR), wt_review_effect(project, KEY, True)]
    adapter = MockAdapter(script)
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: dict.fromkeys(cli.ROLES, adapter))
    at_parent = ["--project", str(siblings)]
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / "frontend", verify.MergePreflightError("forced"))
        assert cli.main(["run", *at_parent, "--run-id", "live"]) == 0
    capsys.readouterr()
    cli.main(["status", "live", *at_parent])
    status = capsys.readouterr().out
    assert "backend landed" in status and "frontend commit" in status
    (task,) = machine_json(["status", "live", *at_parent, "--json"], capsys)["tasks"]
    assert "landed" in task["repositories"]["backend"]
    assert "landed" not in task["repositories"]["frontend"]

    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    (run_dir / "engine.pid").unlink()  # it names this process; a real engine has exited
    assert cli.main(["resume", "live", *at_parent]) == 0, capsys.readouterr().err
    assert load_state(run_dir).finished
    assert content(siblings, "frontend") == "frontend change\n"
    assert "done" in project.sprint_status.read_text()
    assert not (project.project / ".bmad-loop" / "runs").exists()


@pytest.mark.parametrize("entry_id", ["1", '"01"'])
def test_a_ticket_run_from_the_parent_folder(siblings, project, entry_id, monkeypatch, capsys):
    """`run`, `status` and `resume` over the real ``tickets.py`` and engine: only the
    coding session is scripted, and one code merge fails on the way."""
    from conftest import EntrySpec, EpicSpec, v7_layout, write_ticket_tree
    from test_cli import TICKETS_POLICY, _make_tickets_validate_pass
    from test_tickets_engine import _write_plan

    from bmad_loop.adapters.base import SessionResult

    _make_tickets_validate_pass(project, monkeypatch, capsys)
    docs = project.project
    layout = v7_layout(docs)
    write_ticket_tree(layout, (EpicSpec(1, "epic-cart", "Cart", (EntrySpec(1, "Cart model"),)),))
    folder = ticketlayout.epic_folder(layout.initiative_folder, "epic-cart")
    breakdown = ticketlayout.breakdown_dir(folder) / "tickets.toml"
    text = breakdown.read_text()
    assert "\nid = 1\n" in text
    text = text.replace("\nid = 1\n", f"\nid = {entry_id}\n")  # tickets.py reads both as 1
    breakdown.write_text(text.replace("[[entry]]", '[[entry]]\nrepos = ["backend", "frontend"]', 1))
    paths = replace(project, initiative_folder=layout.initiative_folder)
    unmapped = multirepo.unmapped_items(paths, workspace(), "tickets")
    assert unmapped and not [line for line in unmapped if "epic-cart/" in line]
    parent_policy(siblings, docs, TICKETS_POLICY)
    git(docs, "add", "-A")
    git(docs, "commit", "-qm", "map")

    def session(spec):
        for name, checkout in checkouts_of(spec).items():
            (Path(checkout["checkout"]) / "src.txt").write_text(f"{name} ticket\n")
        plan = Path(spec.expected_spec)
        _write_plan(plan, "built", ticket="1", baseline=verify.rev_parse_head(Path(spec.cwd)))
        result = {"workflow": "auto-dev", "spec_file": str(plan), "status": "built"}
        return SessionResult(status="completed", result_json=result)

    adapter = MockAdapter([session])
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: dict.fromkeys(cli.ROLES, adapter))
    at_parent = ["--project", str(siblings)]
    with monkeypatch.context() as patched:
        interrupt_merge(patched, siblings / "frontend", verify.MergePreflightError("forced"))
        rc = cli.main(["run", *at_parent, "--run-id", "live", "--max-stories", "1"])
    out = capsys.readouterr()
    assert rc == 0 and content(siblings, "backend") == "backend ticket\n", out
    assert content(siblings, "frontend") != "frontend ticket\n"
    cli.main(["status", "live", *at_parent])
    status = capsys.readouterr().out
    assert "backend landed" in status and "tickets board unavailable" not in status

    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    (run_dir / "engine.pid").unlink()  # it names this process; a real engine has exited
    assert cli.main(["resume", "live", *at_parent]) == 0, capsys.readouterr().err
    assert load_state(run_dir).tasks["1.1"].phase == Phase.DONE, capsys.readouterr()
    assert content(siblings, "frontend") == "frontend ticket\n"
    assert not (docs / ".bmad-loop" / "runs").exists()


def stories_project(siblings, project, capsys) -> None:
    """A parent folder ready for `bmad-loop run --spec epic`: two stories, the first
    with a checkpoint once it has landed."""
    from conftest import install_dev_base_skills
    from test_stories_engine import entry, setup_stories

    install_bmad_config(project)
    install_dev_base_skills(project.project, folder_id=True)
    assert cli.main(["init", "--project", str(siblings)]) == 0
    parent_policy(siblings, project.project, "[review]\nenabled = false\n" + CHECKS)
    stories = [
        entry("1", title="Log in", repos=["backend"], done_checkpoint=True),
        entry("2", title="Log out", repos=["frontend"]),
    ]
    setup_stories(project, stories, spec_folder="epic")
    capsys.readouterr()


def stories_dev(*, escalation: str = ""):
    from test_stories_engine import stories_dev_effect

    def effect(spec):
        for name, checkout in checkouts_of(spec).items():
            (Path(checkout["checkout"]) / "src.txt").write_text(f"{name} story\n")
        result = stories_dev_effect(write_src=False)(spec)
        if escalation:
            result.result_json["escalations"] = [
                {"type": "gap", "severity": "CRITICAL", "detail": escalation}
            ]
        return result

    return effect


def scripted(monkeypatch, script) -> MockAdapter:
    adapter = MockAdapter(list(script))
    monkeypatch.setattr(cli, "_make_adapters", lambda *a, **k: dict.fromkeys(cli.ROLES, adapter))
    return adapter


def test_a_stories_run_from_the_parent_folder(siblings, project, monkeypatch, capsys):
    """`run`, `status` and `resume` in stories mode. The first story's documents
    worktree is gone by the time its checkpoint card reads the manifest."""
    stories_project(siblings, project, capsys)
    scripted(monkeypatch, [stories_dev(), stories_dev()])
    at_parent = ["--project", str(siblings)]
    rc = cli.main(["run", *at_parent, "--run-id", "live", "--spec", "epic"])
    out = capsys.readouterr()
    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    state = load_state(run_dir)
    assert rc == 0 and state.paused_reason, out
    assert content(siblings, "backend") == "backend story\n", (out, state.paused_reason)

    cli.main(["status", "live", *at_parent])
    status = capsys.readouterr().out
    assert "Log in" in status and "Log out" in status, status
    task = state.tasks["1"]
    assert not Path(task.worktree_path).exists()
    for root in (
        runs.task_stories_root(task, state),
        runs.live_stories_root(task, state, siblings),
    ):
        assert root == project.project
    assert runs.stories_reach_the_redrive(task, state, isolated_redrive=True) is False
    assert runs._upstream_artifacts_folder(state) == project.project / "epic"

    (run_dir / "engine.pid").unlink()  # it names this process; a real engine has exited
    assert cli.main(["resume", "live", *at_parent]) == 0, capsys.readouterr().err
    assert load_state(run_dir).finished, capsys.readouterr()
    assert content(siblings, "frontend") == "frontend story\n"


def test_the_dashboard_reads_a_stories_manifest_from_the_documents(siblings, project, capsys):
    pytest.importorskip("textual")
    from bmad_loop.tui import data

    stories_project(siblings, project, capsys)
    state = RunState(
        run_id="live", project=str(siblings), started_at="now", source="stories", spec_folder="epic"
    )
    board = data.BOARD_LOADERS["stories"](siblings, state)
    assert [row.title for row in board] == ["Log in", "Log out"]
    assert data.stories_overview(siblings, str(project.project / "epic"))


async def test_the_start_dialog_previews_stories_from_the_documents(
    siblings, project, monkeypatch, capsys
):
    pytest.importorskip("textual")
    from textual.app import App
    from textual.widgets import Input, Select, Static

    from bmad_loop.tui.screens.modals import StartRunModal

    stories_project(siblings, project, capsys)
    app = App()
    async with app.run_test() as pilot:
        modal = StartRunModal(siblings)
        await app.push_screen(modal)
        await pilot.pause()
        modal.query_one("#source", Select).value = "stories"
        modal.query_one("#spec-folder", Input).value = "epic"
        modal._refresh_preview()
        body = str(modal.query_one("#preview-body", Static).render())
    assert "2 stories" in body and "Log in" in body, body


@pytest.mark.parametrize("mode", ["sprint", "stories"])
def test_the_resolve_agent_starts_where_its_skill_is(siblings, project, mode, monkeypatch, capsys):
    if mode == "stories":
        stories_project(siblings, project, capsys)
        key, extra, script = "1", ["--spec", "epic"], [stories_dev(escalation="which login?")]
    else:
        install_bmad_config(project)
        install_base_skills(project)
        assert cli.main(["init", "--project", str(siblings)]) == 0
        parent_policy(siblings, project.project, CHECKS)
        assign(project)
        key, extra, script = KEY, [], [escalate(project)]
    adapter = scripted(monkeypatch, script)
    at_parent = ["--project", str(siblings)]
    assert cli.main(["run", *at_parent, "--run-id", "live", *extra]) == 0
    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    assert load_state(run_dir).tasks[key].phase == Phase.ESCALATED, capsys.readouterr()
    (run_dir / "engine.pid").unlink()  # it names this process; a real engine has exited

    started = []

    def argv(spec):
        started.append(Path(spec.cwd))
        return [sys.executable, "-c", "import os; print('agent in', os.getcwd())"]

    monkeypatch.setattr(adapter, "interactive_argv", argv, raising=False)
    monkeypatch.setattr(adapter, "interactive_env", lambda spec: {}, raising=False)
    monkeypatch.setattr(cli, "_confirm", lambda _q: False)
    capsys.readouterr()
    cli.main(["resolve", "live", *at_parent])
    (cwd,) = started
    assert cwd == project.project and list(cwd.glob(".*/skills/bmad-loop-resolve"))
    assert "stays project-rooted" not in capsys.readouterr().err
    context = json.loads((run_dir / "resolve" / key / "context.json").read_text())
    assert context["project_root"] == project.project.as_posix()
    records = load_state(run_dir).tasks[key].code_repos
    assert context["code_repos"] == {
        name: {
            "checkout": Path(record["active"]).as_posix(),
            "repository": (siblings / name).as_posix(),
            "target": "main",
        }
        for name, record in records.items()
    }
    assert "backend" in context["code_repos"]
    if mode == "stories":
        assert context["stories"]["story"]["title"] == "Log in"


def test_an_epic_is_closed_from_the_parent_folder(siblings, project, monkeypatch, capsys):
    """`resolve` at an epic boundary: the agent needs its skill, its working directory
    and the ticket tree, and all three are in the BMAD repository."""
    from test_cli import _EPIC_CART_DIR, TICKETS_POLICY, _make_tickets_validate_pass

    from bmad_loop import resolve, ticketstore

    _make_tickets_validate_pass(project, monkeypatch, capsys)
    docs = project.project
    parent_policy(siblings, docs, TICKETS_POLICY)
    skill = docs / ".claude" / "skills" / resolve.EPIC_CLOSE_SKILL / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("---\nname: bmad-agent-po\n---\n")
    git(docs, "add", "-A")
    git(docs, "commit", "-qm", "setup")
    paths = bmadconfig.load_paths(siblings, want_tickets=True)
    topology = ticketstore.assess_store(paths, "worktree")
    state = RunState(
        run_id="live",
        project=str(siblings),
        repo_root=str(docs),
        started_at="now",
        source="tickets",
        initiative=paths.active_initiative,
        initiative_folder=str(paths.initiative_folder),
        store_topology=topology.to_dict(),
        policy_snapshot=policy.load(siblings / ".bmad-loop" / "policy.toml").to_dict(),
        ticket_epic_closures={"epic-cart": "accepted"},
        paused_stage="epic-boundary",
        paused_reason="close epic-cart",
        paused_story_key="epic-cart",
    )
    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    run_dir.mkdir(parents=True)
    save_state(run_dir, state)
    started = []

    def close(spec):
        started.append(Path(spec.cwd))
        epic = docs / _EPIC_CART_DIR / "epic-cart.md"
        epic.write_text(epic.read_text().replace("status: in-progress", "status: done"))
        git(docs, "commit", "-qam", "close epic-cart")
        return [sys.executable, "-c", "pass"]

    adapter = scripted(monkeypatch, [])
    monkeypatch.setattr(adapter, "interactive_argv", close, raising=False)
    monkeypatch.setattr(adapter, "interactive_env", lambda spec: {}, raising=False)
    capsys.readouterr()
    rc = cli.main(["resolve", "live", "--project", str(siblings), "--no-resume"])
    assert rc == 0, capsys.readouterr().err
    assert started == [docs]
    assert "epic-close-verified" in [e.get("kind") for e in Journal(run_dir).entries()]


def test_the_resolve_context_follows_a_moved_workspace(siblings, project):
    from bmad_loop import resolve

    assign(project)
    engine = build(siblings, project, [escalate(project)])
    assert engine.run().escalated == 1
    moved = siblings.with_name(siblings.name + "-moved")
    siblings.rename(moved)
    run_dir = moved / engine.run_dir.relative_to(siblings)
    path, _, _ = resolve.build_context(
        load_state(run_dir),
        run_dir,
        KEY,
        isolation="worktree",
        project_root=moved,
        code_root=moved / "sandbox",
    )
    context = json.loads(path.read_text())
    assert context["project_root"] == (moved / "sandbox").as_posix()
    assert context["code_repos"].keys() == set(PAIR)
    for name, repo in context["code_repos"].items():
        assert repo["repository"] == (moved / name).as_posix()
        assert Path(repo["checkout"]).is_dir() and Path(repo["checkout"]).is_relative_to(moved)


def test_a_moved_workspace_takes_its_ticket_store_along(siblings, project):
    """`resume` after the parent folder was renamed: the engine, its mounts and its
    marks must agree on where the store is now."""
    from bmad_loop.tickets_engine import TicketsEngine
    from bmad_loop.ticketstore import StoreTopology

    install_bmad_config(project)
    before = siblings.parent / "before-the-move"
    store = StoreTopology("T2", "shared-in-project", "none", before / "sandbox" / "_bmad-output")
    pol = workspace_policy()
    state = RunState(
        run_id="test",
        project=str(before),
        repo_root=str(project.project),
        started_at="now",
        source="tickets",
        store_topology=store.to_dict(),
        policy_snapshot=pol.to_dict(),
    )
    run_dir = siblings / ".bmad-loop" / "runs" / "test"
    engine = TicketsEngine(
        paths=bmadconfig.load_paths(siblings),
        policy=pol,
        adapter=MockAdapter([]),
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
    )
    assert engine.paths.shared_store == project.project / "_bmad-output"
    assert engine.store_topology.store_root == engine.paths.shared_store


def test_an_unresolvable_documents_folder_is_a_board_fault_not_a_crash(
    siblings, project, monkeypatch
):
    pytest.importorskip("textual")
    from bmad_loop.tui import data

    install_bmad_config(project)
    real = Path.resolve

    def resolve(self, strict=False):
        if self.name == "sandbox":
            raise OSError(64, "the network name was deleted")
        return real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    data._paths_cache.clear()
    assert multirepo.documents_root(siblings) == project.project
    assert data._project_paths(siblings) is None
    assert "network name was deleted" in data._paths_fault[siblings]
    assert data.project_tickets_overview(siblings).fault


@pytest.mark.parametrize("chosen_has_tea", [True, False])
async def test_settings_judge_plugins_by_the_repository_being_saved(
    siblings, project, _project_template, monkeypatch, chosen_has_tea
):
    """Editing ``workspace.bmad`` in the form moves what a plugin's own check reads."""
    pytest.importorskip("textual")
    from textual.app import App
    from textual.widgets import Input

    from bmad_loop.tui.screens.settings_screen import SettingsScreen
    from bmad_loop.tui.settings import PolicyDoc

    install_bmad_config(project)
    other = siblings / "other-docs"
    copy_project(_project_template, other)
    tea = (other if chosen_has_tea else project.project) / "_bmad" / "tea" / "config.yaml"
    tea.parent.mkdir(parents=True)
    tea.write_text("test_artifacts: '{project-root}/test-artifacts'\n")
    parent_policy(siblings, project.project, '[plugins]\nenabled = ["tea"]\n')
    path = siblings / ".bmad-loop" / "policy.toml"
    errors: list[str | None] = []
    app = App()
    async with app.run_test() as pilot:
        screen = SettingsScreen(siblings, PolicyDoc.load(path))
        monkeypatch.setattr(screen, "_show_errors", lambda text: errors.append(text))
        await app.push_screen(screen)
        await pilot.pause()
        screen.query_one("#workspace-bmad", Input).value = "other-docs"
        screen.action_save()
        await pilot.pause()
    saved = policy.load_workspace(path).bmad
    assert saved == ("other-docs" if chosen_has_tea else "sandbox"), errors
    assert any("not installed" in str(e) for e in errors) is not chosen_has_tea


async def test_settings_can_be_saved_with_a_plugin_that_reads_the_documents(
    siblings, project, monkeypatch
):
    pytest.importorskip("textual")
    from textual.app import App

    from bmad_loop.tui.screens.settings_screen import SettingsScreen
    from bmad_loop.tui.settings import PolicyDoc

    install_bmad_config(project)
    tea = project.project / "_bmad" / "tea" / "config.yaml"
    tea.parent.mkdir()
    tea.write_text("test_artifacts: '{project-root}/test-artifacts'\n")
    parent_policy(siblings, project.project, '[plugins]\nenabled = ["tea"]\n')
    path = siblings / ".bmad-loop" / "policy.toml"
    app = App()
    async with app.run_test() as pilot:
        screen = SettingsScreen(siblings, PolicyDoc.load(path))
        errors = []
        monkeypatch.setattr(screen, "_show_errors", lambda text: errors.append(text))
        await app.push_screen(screen)
        await pilot.pause()
        path.unlink()
        screen.action_save()
        await pilot.pause()
    assert path.is_file(), errors
    assert "tea" in path.read_text()


def test_init_installs_into_the_documents_repository(siblings, project, capsys):
    install_bmad_config(project)
    before = (siblings / ".bmad-loop" / "policy.toml").read_text()
    assert cli.main(["init", "--project", str(siblings)]) == 0
    assert (project.project / ".claude" / "skills" / "bmad-loop-map-repos" / "SKILL.md").is_file()
    assert (siblings / ".bmad-loop" / "policy.toml").read_text() == before
    assert not (siblings / ".claude").exists()


def test_init_names_a_broken_layout(siblings, capsys):
    policy_file = siblings / ".bmad-loop" / "policy.toml"
    policy_file.write_text(CONFIG.replace('mobile = "mobile"', 'mobile = "nowhere"'))
    assert cli.main(["init", "--project", str(siblings)]) == 1
    assert "workspace.repos.mobile" in capsys.readouterr().err


def parent_policy(siblings, docs: Path, extra: str) -> None:
    """The parent's policy, and none in the documents repository: a helper that reads
    the wrong one finds only defaults."""
    (siblings / ".bmad-loop" / "policy.toml").write_text(CONFIG + extra)
    (docs / ".bmad-loop" / "policy.toml").unlink(missing_ok=True)


@pytest.fixture
def siblings_v7(project_v7, _project_template):
    parent = project_v7.project.parent
    for name in (*PAIR, "mobile"):
        copy_project(_project_template, parent / name)
    (parent / ".bmad-loop").mkdir()
    parent_policy(parent, project_v7.project, TICKETS)
    return parent


TICKETS = '[stories]\nsource = "tickets"\n'


def test_a_custom_profile_beside_the_policy_is_used_everywhere(siblings, project, capsys):
    install_bmad_config(project)
    packaged = Path(cli.__file__).parent / "data" / "profiles" / "claude.toml"
    custom = siblings / ".bmad-loop" / "profiles" / "mine.toml"
    custom.parent.mkdir()
    custom.write_text(
        packaged.read_text()
        .replace('name = "claude"', 'name = "mine"')
        .replace('skill_tree = ".claude/skills"', 'skill_tree = ".mine/skills"')
    )
    parent_policy(siblings, project.project, '[adapter]\nname = "mine"\n')
    argv = ["--project", str(siblings)]
    assert cli.main(["init", *argv]) == 0, capsys.readouterr().out
    assert (project.project / ".mine" / "skills" / "bmad-loop-map-repos").is_dir()
    capsys.readouterr()
    findings = machine_json(["validate", *argv, "--json"], capsys, rc=1)["findings"]
    assert not [f for f in findings if f["check"] == "adapter.profile"]
    missing = [
        f for f in findings if f["check"].startswith("skills.") and f["severity"] == "problem"
    ]
    assert missing and all(".mine/skills" in f["message"] for f in missing), missing


def test_plugins_are_judged_where_the_engine_loads_them(siblings, project, capsys):
    install_bmad_config(project)
    for root, name in ((siblings, "beside-policy"), (project.project, "in-documents")):
        folder = root / ".bmad-loop" / "plugins" / name
        folder.mkdir(parents=True)
        (folder / "plugin.toml").write_text(
            f'[plugin]\nname = "{name}"\nversion = "1"\napi_version = 1\n'
        )
    paths = bmadconfig.load_paths(siblings)
    assert (paths.plugin_root, paths.config_root) == (siblings, siblings)
    assert paths.repo_root == project.project
    cli.main(["plugins", "--project", str(siblings)])
    listed = capsys.readouterr().out
    assert "beside-policy" in listed and "in-documents" not in listed
    engine = build(siblings, project, [])
    assert engine._control_root == paths.plugin_root


def test_confirm_marks_a_ticket_as_the_parent_policy_says(
    siblings_v7, project_v7, monkeypatch, capsys
):
    from test_cli import _park_ticket

    from bmad_loop import frontmatter

    plan = _park_ticket(project_v7, policy_text="")
    parent_policy(siblings_v7, project_v7.project, TICKETS + '[tickets]\nmark_done = "never"\n')
    monkeypatch.setattr(cli, "_confirm", lambda _q: True)
    assert cli.main(["confirm", "--project", str(siblings_v7), "1.1"]) == 0, capsys.readouterr()
    assert frontmatter.status_of(frontmatter.read_frontmatter(plan)) == "built"


@pytest.mark.parametrize(
    "extra,refusal",
    [
        (f'[workspace.verify]\nbackend = ["{_FAIL}"]\n', "[backend]"),
        (f'[verify]\ncommands = ["{_FAIL}"]\n', "[backend]"),
        (
            f'[[workspace.integration]]\nrepos = ["backend", "frontend"]\ncommand = "{_FAIL}"\n',
            "[backend+frontend]",
        ),
        (f'[workspace.verify]\nmobile = ["{_FAIL}"]\nbackend = ["{_OK}"]\n', None),
    ],
    ids=["own", "shared", "integration", "other-repo"],
)
def test_confirm_reverifies_the_code_repositories(
    siblings, project, extra, refusal, monkeypatch, capsys
):
    from test_cli import _park_story

    install_bmad_config(project)
    _park_story(project)
    (project.implementation_artifacts / "story-repos.yaml").write_text(
        f"{KEY}: [backend, frontend]\n"
    )
    parent_policy(siblings, project.project, extra)
    monkeypatch.setattr(cli, "_confirm", lambda _q: True)
    rc = cli.main(["confirm", "--project", str(siblings), KEY, "--reverify"])
    err = capsys.readouterr().err
    if refusal is None:
        assert rc == 0, err
    else:
        assert rc == 1 and refusal in err
        assert "awaiting-operator" in project.sprint_status.read_text()


def test_confirm_refuses_to_reverify_what_it_cannot_route(siblings, project, monkeypatch, capsys):
    from test_cli import _park_story

    install_bmad_config(project)
    _park_story(project)
    parent_policy(siblings, project.project, f'[verify]\ncommands = ["{_OK}"]\n')
    monkeypatch.setattr(cli, "_confirm", lambda _q: True)
    assert cli.main(["confirm", "--project", str(siblings), KEY, "--reverify"]) == 1
    assert "story-repos.yaml" in capsys.readouterr().err


def test_status_reads_the_ticket_tree_from_the_documents(siblings_v7, project_v7, capsys):
    run_dir = siblings_v7 / ".bmad-loop" / "runs" / "live"
    run_dir.mkdir(parents=True)
    state = RunState(
        run_id="live",
        project=str(siblings_v7),
        repo_root=str(project_v7.project),
        started_at="now",
        source="tickets",
        initiative=project_v7.initiative,
        initiative_folder=str(project_v7.initiative_folder),
    )
    save_state(run_dir, state)
    cli.main(["status", "live", "--project", str(siblings_v7)])
    out = capsys.readouterr().out
    assert "tickets board unavailable" not in out and "1.1" in out


def test_an_initiative_chain_runs_from_the_parent(siblings, project, monkeypatch, capsys):
    from test_cli import CHAIN_AUTH, CHAIN_BILLING, CHAIN_POLICY, _chain_project

    built = _chain_project(project, monkeypatch, capsys, ["drain", "drain"])
    parent_policy(siblings, project.project, CHAIN_POLICY)
    rc = cli.main(["run", "--project", str(siblings)])
    assert rc == 0, capsys.readouterr().err
    assert [state.initiative for _, state, _ in built] == [CHAIN_AUTH, CHAIN_BILLING]
    assert all(run_dir.is_relative_to(siblings / ".bmad-loop") for _, _, run_dir in built)


def test_the_dashboard_follows_the_documents_config(siblings_v7, project_v7):
    pytest.importorskip("textual")
    from bmad_loop.tui import data

    first = data._project_paths(siblings_v7, want_tickets=True)
    assert first is not None and first.active_initiative == project_v7.initiative
    board = data.project_tickets_overview(siblings_v7)
    assert board.fault is None and board.rows
    layer = project_v7.project / "_bmad" / "custom" / "config.user.toml"
    layer.write_text('[core]\nactive_initiative = "initiative-other"\n')
    second = data._project_paths(siblings_v7, want_tickets=True)
    assert second is not None and second.active_initiative == "initiative-other"


def test_sweep_is_refused_in_a_workspace(siblings, project, capsys):
    install_bmad_config(project)
    assert cli.main(["sweep", "--project", str(siblings)]) == 1
    assert "does not support a workspace" in capsys.readouterr().err


def test_deleting_a_run_deregisters_its_code_worktrees(siblings, project):
    assign(project)
    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1))
    engine = build(siblings, project, [reject(project)], pol=pol)
    assert engine.run().deferred == 1 and code_worktrees(siblings, "backend")
    runs.delete_run(siblings, engine.run_dir, force=True)
    assert not code_worktrees(siblings, "backend")


def test_private_submodule_clones_are_named_before_they_go(siblings, project, tmp_path, capsys):
    """A submodule a build initialized lives in the worktree's own admin dir, so its
    unpushed commits go with the worktree. Deleting the run says so."""
    from test_coordinator_io import _add_submodule

    assign(project)

    def with_submodule(spec):
        _add_submodule(Path(checkouts_of(spec)["backend"]["checkout"]), tmp_path)
        return reject(project)(spec)

    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1))
    engine = build(siblings, project, [with_submodule], pol=pol)
    assert engine.run().deferred == 1
    capsys.readouterr()
    runs.delete_run(siblings, engine.run_dir, force=True)
    err = capsys.readouterr().err
    assert "submodule clone" in err and "vendor/sub" in err


def test_a_teardown_journals_the_clone_it_destroys(siblings, project, tmp_path):
    from test_coordinator_io import _add_submodule

    assign(project)

    def with_submodule(spec):
        _add_submodule(Path(checkouts_of(spec)["backend"]["checkout"]), tmp_path)
        return reject(project)(spec)

    limits = policy.LimitsPolicy(max_dev_attempts=1)
    pol = workspace_policy(limits=limits, keep_failed=False)
    engine = build(siblings, project, [with_submodule], pol=pol)
    assert engine.run().deferred == 1
    lines = [r["error"] for r in rows(engine, "worktree-teardown-degraded")]
    assert any("vendor/sub" in line for line in lines), lines


@pytest.mark.parametrize("locked", [False, True])
def test_reclaiming_a_run_names_the_clones_of_other_lost_worktrees(
    siblings, project, tmp_path, locked
):
    """The prune covers a whole code repository, other runs' leftovers included."""
    from test_coordinator_io import _add_submodule

    backend = siblings / "backend"
    lost = tmp_path / "lost-worktree"
    git(backend, "worktree", "add", "-q", "--detach", str(lost))
    _add_submodule(lost, tmp_path)
    clone = Path(git(lost, "rev-parse", "--absolute-git-dir").strip()) / "modules/vendor/sub"
    if locked:
        git(backend, "worktree", "lock", str(lost))
    shutil.rmtree(lost)

    assign(project)
    pol = workspace_policy(limits=policy.LimitsPolicy(max_dev_attempts=1))
    engine = build(siblings, project, [reject(project)], pol=pol)
    assert engine.run().deferred == 1
    handled, fault = runs.reconcile_orphan_worktrees(project.project, engine.run_dir)
    assert handled and fault is None
    assert clone.exists() is locked
    (line,) = [r["error"] for r in rows(engine, "worktree-teardown-degraded")]
    assert str(clone) in line and ("survived" in line) is locked


def test_records_survive_a_state_round_trip(siblings, project):
    state = RunState(run_id="test", project=str(siblings), started_at="now")
    record = {"repo": "/x", "active": "/x", "base": "a", "commit": "b", "landed": "b"}
    state.tasks[KEY] = StoryTask(
        story_key=KEY, epic=1, phase=Phase.BUILT, code_repos={"backend": record}
    )
    run_dir = siblings / ".bmad-loop" / "runs" / "test"
    run_dir.mkdir(parents=True)
    save_state(run_dir, state)
    loaded = load_state(run_dir).tasks[KEY]
    assert loaded.code_repos == {"backend": record}
    assert multirepo.committed(loaded) and "landed b" in loaded.repo_summary()
    assert "code_repos" not in StoryTask(story_key="x", epic=1).to_dict()
