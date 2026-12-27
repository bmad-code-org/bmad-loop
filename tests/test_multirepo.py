"""Sibling-repository workspaces (`bmad_loop.multirepo`).

The sandbox is a parent folder outside Git holding the documents repository
(``sandbox``, the ``project`` fixture) beside ``backend``, ``frontend`` and
``mobile``. Stories target backend and frontend; mobile is the control nothing may
touch. Sessions are scripted, so no test consumes a token.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import copy_project, git, install_base_skills, install_bmad_config
from test_engine_worktree import (
    commit_sprint,
    wt_bad_dev,
    wt_dev_effect,
    wt_policy,
    wt_review_effect,
)

from bmad_loop import bmadconfig, cli, multirepo, policy, runs, ticketlayout, verify
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.engine import Engine
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import Phase, RunState, StoryTask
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
        for name in names:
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


def rows(engine, kind: str) -> list[dict]:
    return [e for e in Journal(engine.run_dir).entries() if e.get("kind") == kind]


def code_worktrees(siblings, name: str) -> list[Path]:
    return [p for p in verify.worktree_list(siblings / name) if p.resolve() != siblings / name]


# ------------------------------------------------------------ configuration


def test_paths_resolve_to_the_documents_repository(siblings, project):
    install_bmad_config(project)
    assert bmadconfig.load_paths(siblings).project == project.project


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
        (("backend",), ["[backend] true"]),
        (PAIR, ["[backend] true", "[frontend] true", "[backend+frontend] true"]),
        (
            (*PAIR, "mobile"),
            ["[backend] true", "[frontend] true", "[mobile] true", "[backend+frontend] true"],
        ),
    ],
)
def test_integration_checks_run_once_when_their_repos_are_all_there(siblings, names, ran):
    pol = workspace_policy(
        '[[workspace.integration]]\nrepos = ["backend", "frontend"]\ncommand = "true"\n'
    )
    pol = replace(pol, verify=replace(pol.verify, commands=("true",)))
    records = {name: {"active": str(siblings / name)} for name in names}
    assert [r.command for r in multirepo.commands(pol, records)] == ran


def test_a_failed_repo_check_spares_the_integration_check(siblings):
    pol = workspace_policy(
        CHECKS.replace('frontend = ["git status --short"]', "frontend=['false']")
    )
    records = {name: {"active": str(siblings / name)} for name in PAIR}
    results = multirepo.commands(pol, records)
    assert [r.command for r in results] == ["[backend] git status --short", "[frontend] false"]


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


def test_an_edit_in_an_unselected_repo_pauses_and_is_kept(siblings, project):
    assign(project)
    stray = siblings / "mobile" / "src.txt"
    script = [dev(project, *PAIR, then=lambda _: stray.write_text("stray\n"))]
    engine = build(siblings, project, script)
    summary = engine.run()
    assert summary.paused and str(siblings / "mobile") in str(summary.paused_reason)
    assert stray.read_text() == "stray\n"
    # the finished session is recorded, so a resume goes on to its review
    git(siblings / "mobile", "checkout", "--", "src.txt")
    resumed = resume(siblings, project, engine, [wt_review_effect(project, KEY, True)])
    assert resumed.run().done == 1


def test_a_parallel_run_tells_a_landing_ticket_from_a_stray_edit(siblings, monkeypatch):
    pol = workspace_policy(max_parallel=2)
    task = StoryTask(story_key="1.1", epic=0)
    before = multirepo.observe_bystanders(siblings, pol, task)
    backend = siblings / "backend"
    git(backend, "commit", "--allow-empty", "-qm", "another ticket landed")
    assert multirepo.changed_bystanders(before, pol) == []

    (backend / "src.txt").write_text("half merged\n")
    monkeypatch.setattr(multirepo.time, "sleep", lambda _: git(backend, "checkout", "."))
    assert multirepo.changed_bystanders(before, pol) == []  # clean once it settled

    monkeypatch.setattr(multirepo.time, "sleep", lambda _: None)
    (backend / "src.txt").write_text("stray\n")
    assert multirepo.changed_bystanders(before, pol) == [backend]


def test_a_second_run_cannot_enter_the_workspace(siblings, project):
    assign(project)
    engine = build(siblings, project, [])
    with file_lock(siblings / ".bmad-loop" / "workspace.lock", blocking=False):
        summary = engine.run()
    assert summary.paused and "another run is active" in str(summary.paused_reason)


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


def test_a_conflict_is_finished_by_hand_and_resumed(siblings, project):
    assign(project)
    engine = build(
        siblings,
        project,
        [
            dev(project, *PAIR),
            wt_review_effect(project, KEY, True),
        ],
    )
    real_finalize = multirepo.finalize

    def finalize_then_move(*args, **kwargs):
        real_finalize(*args, **kwargs)
        move_target(siblings, "frontend", "src.txt")({})

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(multirepo, "finalize", finalize_then_move)
        summary = engine.run()
    assert summary.paused and "does not merge into" in str(summary.paused_reason)
    assert content(siblings, "frontend") == "operator\n"
    branch = load_state(engine.run_dir).tasks[KEY].code_repos["frontend"]["branch"]
    git(siblings / "frontend", "merge", "-q", "-X", "theirs", "-m", "by hand", branch)
    by_hand = head(siblings, "frontend")
    assert resume(siblings, project, engine).run().done == 1
    assert head(siblings, "frontend") == by_hand


@pytest.mark.parametrize(
    "mode,moved,checked",
    [("if-moved", True, True), ("if-moved", False, False), ("always", False, True)],
)
def test_the_merged_code_is_rechecked_when_it_differs(siblings, project, mode, moved, checked):
    assign(project)
    engine = build(
        siblings,
        project,
        [dev(project, *PAIR), wt_review_effect(project, KEY, True)],
        pol=workspace_policy(verify_candidate=mode),
    )
    real_finalize = multirepo.finalize

    def finalize_then_move(*args, **kwargs):
        real_finalize(*args, **kwargs)
        if moved:
            move_target(siblings, "frontend")({})

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(multirepo, "finalize", finalize_then_move)
        assert engine.run().done == 1
    assert bool(rows(engine, "workspace-check")) is checked


def test_a_failing_recheck_blocks_every_merge(siblings, project):
    assign(project)
    # passes on the item's own checkouts, fails once the operator's file is merged in
    extra = '[workspace.verify]\nfrontend = ["test ! -e other.txt"]\n'
    engine = build(
        siblings,
        project,
        [dev(project, *PAIR), wt_review_effect(project, KEY, True)],
        pol=workspace_policy(extra),
    )
    backend = head(siblings, "backend")
    real_finalize = multirepo.finalize

    def finalize_then_move(*args, **kwargs):
        real_finalize(*args, **kwargs)
        move_target(siblings, "frontend")({})

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(multirepo, "finalize", finalize_then_move)
        summary = engine.run()
    assert summary.paused and "the merged code failed" in str(summary.paused_reason)
    assert head(siblings, "backend") == backend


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


def test_dry_run_and_validate_from_the_parent(siblings, project, capsys):
    install_bmad_config(project)
    commit_sprint(project, {KEY: "ready-for-dev"})
    assert cli.main(["run", "--project", str(siblings), "--dry-run"]) == 0
    assert "isolation: worktree" in capsys.readouterr().out
    cli.main(["validate", "--project", str(siblings), "--json"])
    findings = json.loads(capsys.readouterr().out)["findings"]
    by_check = {f["check"]: f for f in findings}
    assert by_check["workspace.layout"]["severity"] == "ok"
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
    cli.main(["status", "live", *at_parent, "--json"])
    (task,) = json.loads(capsys.readouterr().out)["tasks"]
    assert "landed" in task["repositories"]["backend"]
    assert "landed" not in task["repositories"]["frontend"]

    run_dir = siblings / ".bmad-loop" / "runs" / "live"
    (run_dir / "engine.pid").unlink()  # it names this process; a real engine has exited
    assert cli.main(["resume", "live", *at_parent]) == 0, capsys.readouterr().err
    assert load_state(run_dir).finished
    assert content(siblings, "frontend") == "frontend change\n"
    assert "done" in project.sprint_status.read_text()
    assert not (project.project / ".bmad-loop" / "runs").exists()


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
    assert multirepo.fully_landed(loaded) and "landed b" in loaded.repo_summary()
    assert "code_repos" not in StoryTask(story_key="x", epic=1).to_dict()
