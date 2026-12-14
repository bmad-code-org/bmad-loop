"""Phase 3: isolation="worktree" — each unit runs in its own git worktree and
merges back into the target branch locally. Sessions run inside the worktree
(spec.cwd), so the effects here write artifacts rebased onto that checkout.

Exercised end-to-end against the conftest `project` sandbox with the mock
adapter (no tmux, no LLM).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import (
    _FAIL,
    _OK,
    _RUN,
    NUL_PATH_RESOLVE_FAULTS,
    UNDECODABLE_LEDGER,
    _exists_run,
    _file_exists_cmd,
    _seeded_then_touch,
    _spec_baseline,
    _touch_run,
    assert_multiline_notice_keeps_its_lines,
    attach_profile,
    crash_at_merge_back,
    fault_locked_ledger_read,
    fault_metadata_probe,
    fault_read_text,
    git,
    grant_plugin,
    hold_integration_lock,
    ignore_before_commit,
    install_bmad_config,
    install_build_auto_skill,
    nested_repo_root_paths,
    refuse_to_resolve,
    session_checkout_root,
    set_sprint,
    write_gated_ledger,
    write_ledger,
    write_spec,
    write_sprint,
)

from bmad_loop import (
    deferredwork,
    platform_util,
    runs,
    sprintstatus,
    verify,
    worktree_flow,
)
from bmad_loop.adapters.base import SessionResult
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.engine import Engine, _publication_refusal, _story_label_stripped
from bmad_loop.install import (
    BMAD_SCRIPTS_SEED_REL,
    CENTRAL_CONFIG_REL,
    DEV_PRIMITIVE_NEW,
    MODULE_SKILLS,
)
from bmad_loop.journal import Journal, load_state, save_state
from bmad_loop.model import PAUSE_ESCALATION, Phase, RunState, SessionRecord, StoryTask, TokenUsage
from bmad_loop.policy import (
    GatesPolicy,
    LimitsPolicy,
    NotifyPolicy,
    OperatorPolicy,
    ParallelPolicy,
    Policy,
    ScmPolicy,
    SkillsPolicy,
    TicketsPolicy,
    VerifyPolicy,
)
from bmad_loop.statemachine import advance
from bmad_loop.verify import (
    branch_exists,
    current_branch,
    rev_parse_head,
    worktree_clean,
    worktree_list,
)
from bmad_loop.workspace import candidate_worktree_path, candidate_worktrees_dir

QUIET = NotifyPolicy(desktop=False, file=True)


def wt_policy(*, limits: LimitsPolicy | None = None, **scm) -> Policy:
    return Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="worktree", **scm),
        limits=limits if limits is not None else LimitsPolicy(),
    )


def commit_sprint(project, statuses: dict[str, str]) -> None:
    """Worktrees are checkouts of a commit, so the sprint board (and artifact
    dirs) must be committed before the run, not left untracked."""
    write_sprint(project, statuses)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "sprint")


def wt_dev_effect(
    project,
    story_key,
    *,
    final_status="done",
    followup_review=True,
    write_src=True,
    closes_deferred=None,
    operator_actions=None,
    deferred=None,
):
    """Dev session running inside the unit worktree (spec.cwd). Mirrors the
    bmad-dev-auto skill: self-finalizes the spec to done, never writes the sprint
    board (the orchestrator advances it via the B2 seam, inside the worktree).
    ``followup_review`` mirrors the skill's `followup_review_recommended` signal;
    defaults True so the review runs under the default trigger = "recommended"."""

    def effect(spec):
        cwd = session_checkout_root(project, spec.cwd)
        wt = project.rebased(cwd)
        baseline = rev_parse_head(cwd)
        if write_src:
            src = cwd / "src.txt"
            src.write_text(src.read_text() + f"change for {story_key}\n")
        sp = wt.implementation_artifacts / f"spec-{story_key}.md"
        # A real dev session creates its artifacts dir. Most rows here commit the
        # board, so the checkout delivers the dir and this is a no-op — but a row
        # over a GITIGNORED board has nothing tracked in there at all, and without
        # this the session would die on the spec write before reaching the gate the
        # row is about (`wt_bundle_dev` in test_sweep.py says the same).
        sp.parent.mkdir(parents=True, exist_ok=True)
        write_spec(
            sp,
            final_status,
            baseline,
            closes_deferred=closes_deferred,
            operator_actions=operator_actions,
            deferred=deferred,
        )
        # NO set_sprint: the orchestrator is the single sprint-status writer
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "tasks_total": 1,
                "tasks_done": 1,
                "verification": [],
                "escalations": [],
                "followup_review_recommended": followup_review,
            },
        )

    return effect


def wt_bad_dev(project, story_key):
    """Dev session that commits inside the unit worktree and then claims a foreign
    baseline. `verify_dev` rejects that NON-fixably, so the retry routes through
    `_rollback_or_pause` — which, inside a mounted worktree, auto-recovers and parks
    the attempt on an `attempt-preserve/*` ref (#161). The one composable way to
    reach an in-worktree rollback; `wt_dev_effect` never does."""

    def effect(spec):
        cwd = spec.cwd
        wt = project.rebased(cwd)
        src = cwd / "src.txt"
        src.write_text(src.read_text() + "bad attempt\n")
        git(cwd, "add", "-A")
        git(cwd, "commit", "-q", "-m", "bad attempt work")
        sp = wt.implementation_artifacts / f"spec-{story_key}.md"
        write_spec(sp, "in-review", "0" * 40)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "escalations": [],
            },
        )

    return effect


def wt_review_effect(project, story_key, clean: bool, patched: int = 0, deferred=None):
    """Follow-up review pass in a worktree — a bmad-dev-auto re-invocation on the
    done spec. ``clean=True`` converges; ``clean=False`` keeps recommending."""

    def effect(spec):
        cwd = spec.cwd
        wt = project.rebased(cwd)
        sp = wt.implementation_artifacts / f"spec-{story_key}.md"
        baseline = _spec_baseline(sp)
        write_spec(sp, "done", baseline, deferred=deferred)
        set_sprint(wt, story_key, "done")
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "status": "done",
                "followup_review_recommended": not clean,
                "escalations": [],
            },
        )

    return effect


def make_engine(project, script, policy=None, run_id="test-run", **kwargs):
    run_dir = project.project / ".bmad-loop" / "runs" / run_id
    adapter = MockAdapter(script, usage_per_session=TokenUsage(input_tokens=10, output_tokens=5))
    state = RunState(run_id=run_id, project=str(project.project), started_at="now")
    engine = Engine(
        paths=project,
        policy=policy or wt_policy(),
        adapter=adapter,
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        **kwargs,
    )
    return engine, adapter


def resume_engine(
    project, engine, script=(), *, policy=None, plugin_grants=None
) -> tuple[Engine, MockAdapter]:
    """Rebuild an Engine over the run's persisted state, as `cli.cmd_resume` does."""
    state = load_state(engine.run_dir)
    # `cli._resume_paused_run` refuses a finished run outright. Without the same
    # refusal here a test can "resume" what the CLI never would, and prove a
    # recovery path that does not exist (#284 round-6 review, finding 1).
    assert not state.finished, "cli._resume_paused_run refuses a finished run"
    # as cli.cmd_resume does before compose_resume; this also resets the
    # `stopped`/`crashed`/`crash_error` flags a crash-replay site resumes from
    state.clear_pause()
    adapter = MockAdapter(list(script))
    new_engine = Engine(
        paths=project,
        policy=policy or engine.policy,
        adapter=adapter,
        run_dir=engine.run_dir,
        # A real resume REOPENS the journal: `cli.cmd_resume` builds a fresh
        # `Journal(run_dir)` and hands it to `runsetup.compose_resume`, so this
        # harness builds the same shape (DW-241). `Journal` is file-backed either
        # way; what a SHARED object leaks across the boundary is its
        # `_log_task`/`_log_path` binding, which stamps `log_task`/`log_pos` onto
        # rows a real resumed engine writes bare. See the row right below.
        journal=Journal(engine.run_dir),
        state=state,
        # mirror cli._resume_paused_run: the run's scope + cap are restored from
        # persisted state so a resumed `--epic N` run keeps its selector.
        epic_filter=state.epic_filter,
        story_filter=state.story_filter,
        max_stories=state.max_stories,
        # a real resume threads the launch's frozen grants (P4); none = fail closed
        **({} if plugin_grants is None else {"plugin_grants": plugin_grants}),
    )
    return new_engine, adapter


def journal_kinds(engine):
    return [e["kind"] for e in engine.journal.entries()]


def test_the_resumed_engine_reopens_the_journal_off_disk(project):
    """The harness's own fidelity: `resume_engine` builds the journal a REAL resume
    builds rather than handing the pre-pause engine's object back (DW-241) — the
    `tests/test_sweep.py` row of the same name, carried over to the one helper this
    file's resume sites now share.

    `cli.cmd_resume` constructs `Journal(run_dir)` and passes it to
    `runsetup.compose_resume`; a fresh `Journal` starts with `_log_task = None`.
    Sharing one object carried the PRE-PAUSE session's `set_active_log` binding across
    the resume boundary, and `Journal.append` stamps `log_task`/`log_pos` onto every
    entry while that binding is set — so every row a resumed engine writes BEFORE
    starting its own session (a replay pre-pass, a resume-carry, a merge replay) was
    stamped with a log from the run before the pause. A real resume writes those rows
    bare. `Journal` holds NO in-memory record list — `append` writes one line to
    `run_dir/journal.jsonl` and `entries()` re-reads it — so the binding is the only
    state a shared object could leak; every `journal_kinds(resumed)` claim in this
    file's resume rows was already round-tripping through disk.

    Graded on the CONSEQUENCE, never on object identity: `resumed.journal is not
    engine.journal` would be tautological and would red for a refactor that changed
    nothing observable.

    Ablation, performed: hand `resume_engine` the pre-pause `engine.journal` back as
    its `journal=` argument and the FINAL assertion reds — the appended row carries
    the pre-pause `log_task` and `log_pos`. That one only: the two `first[...]` lines
    above it are the PREMISE and stay green under both spellings (they describe the
    pre-pause row, stamped either way), and the reopen half stays green too, because
    the file is what both objects read."""
    engine, _ = make_engine(project, [])
    engine.journal.set_active_log("1-1-a-dev-1")  # stands in for the pre-pause session
    engine.journal.append("run-start", cycle=1)
    save_state(engine.run_dir, engine.state)

    resumed, _ = resume_engine(project, engine)

    # reopened, not re-created: the rows already on disk are still what it reads
    assert journal_kinds(resumed) == ["run-start"]
    resumed.journal.append("run-start", cycle=2)
    first, second = [e for e in resumed.journal.entries() if e["kind"] == "run-start"]
    assert (first["cycle"], second["cycle"]) == (1, 2)  # appended AFTER, same file
    assert first["log_task"] == "1-1-a-dev-1"  # premise: the pre-pause row WAS stamped...
    # ...with BOTH fields, so the conclusion below pins both. `0` is deliberate: it is
    # `append`'s `except OSError: size = 0` arm, since no pane log exists on disk here.
    assert first["log_pos"] == 0
    assert "log_task" not in second and "log_pos" not in second


# ----------------------------------------------------------------- happy path


def test_worktree_happy_path_merges_to_target(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head_before = rev_parse_head(project.project)
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    summary = engine.run()

    assert summary.done == 1 and summary.deferred == 0 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DONE
    # the unit's work landed on the target branch (main, checked out in the repo)
    assert engine.state.target_branch == "main"
    assert rev_parse_head(project.project) != head_before
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    # worktree cleaned up, branch deleted (delete_branch default), tree clean
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert not branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert worktree_clean(project.project)
    kinds = journal_kinds(engine)
    assert "worktree-opened" in kinds and "unit-merged" in kinds
    # a clean teardown degrades nothing (gh-139): no warning event is emitted
    assert "worktree-teardown-degraded" not in kinds


def test_isolated_two_story_run_journal_order_is_unchanged(project):
    """The max_parallel=1 regression-equivalence proof for the build/integrate
    split: a clean story then a parking story, run isolated, journal exactly the
    rows they journalled before the split, in the same order. The literal list
    was captured on the pre-split engine; the split adds no live-path row."""
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a"),
            wt_review_effect(project, "1-1-a", clean=True),
            wt_dev_effect(
                project,
                "1-2-b",
                final_status="awaiting-operator",
                operator_actions=["publish the DNS record"],
                followup_review=False,
            ),
        ],
    )
    summary = engine.run()

    assert not summary.paused and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    assert engine.state.tasks["1-2-b"].phase == Phase.AWAITING_OPERATOR
    assert journal_kinds(engine) == [
        "target-branch",
        "story-start",
        "worktree-opened",
        "session-start",
        "session-end",
        "dev-decision",
        "session-start",
        "session-end",
        "review-result",
        "story-done",
        "candidate-composed",
        "candidate-verify",
        "unit-merge-started",
        "candidate-advanced",
        "unit-merged",
        "board-advance-carried",
        "story-start",
        "worktree-opened",
        "session-start",
        "session-end",
        "spec-reconcile-skipped-status",
        "dev-decision",
        "review-skipped-awaiting-operator",
        "story-awaiting-operator",
        "candidate-composed",
        "candidate-verify",
        "unit-merge-started",
        "candidate-advanced",
        "unit-merged",
        "board-advance-carried",
        "retro-run-end-skipped",
        "run-complete",
    ]
    # dispatch order is stamped once per story, and the lane drained in it
    assert engine.state.tasks["1-1-a"].dispatch_seq == 1
    assert engine.state.tasks["1-2-b"].dispatch_seq == 2
    assert engine.state.integration_queue == []
    assert engine.state.integration_cursor == 2


class _LandingPhaseCaptureBus:
    """Hook-bus double recording, at each stage around a unit's commit and
    integration, the phase the plugin context reports beside the task's own."""

    STAGES = ("post_commit", "pre_worktree_teardown", "pre_integrate")

    def __init__(self, engine):
        self.engine = engine
        self.seen: list[tuple[str, str, Phase]] = []

    def active(self, stage):
        return stage in self.STAGES

    def emit(self, stage, ctx):
        task = self.engine.state.tasks[ctx.story_key]
        self.seen.append((stage, ctx.phase, task.phase))
        return ctx


def test_plugins_see_the_landing_phase_while_built(project):
    """BUILT is orchestrator-internal: from post_commit through pre_integrate a
    plugin reads the phase it read before the build/integrate split (`done`),
    while the task itself waits BUILT for integration.

    Ablation: report `str(task.phase)` in `Engine._make_context` and the context
    carries `built` — this FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    capture = _LandingPhaseCaptureBus(engine)
    engine._bus = capture
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert capture.seen == [
        ("post_commit", "done", Phase.BUILT),
        ("pre_worktree_teardown", "done", Phase.BUILT),
        ("pre_integrate", "done", Phase.BUILT),
    ]


class _PreCommitCaptureBus:
    """Hook-bus double recording the real `pre_commit` context the engine builds,
    plus the context the same engine builds for the task as a resume reads it back
    off disk (`StoryTask.to_dict`/`from_dict`), while the unit's worktree is live."""

    def __init__(self, engine):
        self.engine = engine
        self.seen: list[tuple[object, object, str | None]] = []

    def active(self, stage):
        return stage == "pre_commit"

    def emit(self, stage, ctx):
        engine = self.engine
        task = engine.state.tasks[ctx.story_key]
        resumed = StoryTask.from_dict(task.to_dict(engine.state.mount_project(task)))
        self.seen.append((ctx, engine._make_context(stage, resumed), resumed.spec_file))
        return ctx


def test_pre_commit_context_carries_the_anchored_spec_path(project):
    """Plugins get the task's spec anchored on the tree it was recorded against
    (`runs.task_spec_path`), never the raw persisted spelling: under worktree
    isolation a resumed task's `spec_file` is mount-relative, so a plugin reading
    the raw value against its cwd would open the main checkout's copy.

    ABLATION: pass `spec_file=task.spec_file` in `Engine._make_context` and the
    resumed context carries the relative spelling."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    capture = _PreCommitCaptureBus(engine)
    engine._bus = capture
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert len(capture.seen) == 1
    live, resumed, raw = capture.seen[0]
    assert raw and not Path(raw).is_absolute()  # the persisted spelling is mount-relative
    assert resumed.spec_file == live.spec_file
    spec = Path(resumed.spec_file)
    assert spec.is_absolute()
    assert spec.is_relative_to(Path(live.worktree))
    assert spec.parts[-len(Path(raw).parts) :] == Path(raw).parts


def test_pre_commit_ctx_project_dir_is_worktree_mount(project):
    """Under worktree isolation the pre_commit context's `project_dir` is the BMAD
    project inside the unit's mounted worktree — where the gate sessions just
    wrote their reports — never the main checkout.

    ABLATION: drop `project_dir=` from `Engine._make_context`'s base and the
    context carries None — this FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    capture = _PreCommitCaptureBus(engine)
    engine._bus = capture
    assert engine.run().done == 1

    assert len(capture.seen) == 1
    live, _resumed, _raw = capture.seen[0]
    assert live.project_dir is not None
    mounted = Path(live.project_dir).resolve()
    assert mounted.is_relative_to(Path(live.worktree).resolve())
    assert mounted != project.project.resolve()
    assert Path(live.spec_file).resolve().is_relative_to(mounted)  # the mount's own tree


def test_isolated_verify_commands_execute_and_classify_in_the_unit_worktree(project, monkeypatch):
    """A relative dev command is rooted on the live isolated checkout.

    The marker exists only under the mounted unit worktree and is gitignored, so
    its successful real command pins execution without merging test residue back
    to the main checkout. The classifier spy delegates to production and pins the
    second cwd hop independently.

    Ablation: hand `project.repo_root` to either verifier call in
    `Engine._verify_commands_with_results`; execution then records rc 1, while a
    classifier-only change leaves the command green but reddens the cwd assertion.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    marker = Path(".bmad-loop") / "runs" / "unit-only-verify.marker"
    assert not (project.repo_root / marker).exists()
    mounted: dict[str, Path] = {}
    base_effect = wt_dev_effect(project, "1-1-a", followup_review=False)

    def dev_with_marker(spec):
        mounted["root"] = spec.cwd.resolve()
        marker_path = spec.cwd / marker
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text("unit only\n", encoding="utf-8")
        return base_effect(spec)

    classified: list[Path] = []
    real_classify = verify.verify_command_results_outcome

    def spy_classify(results, cwd, **kwargs):
        classified.append(cwd.resolve())
        return real_classify(results, cwd, **kwargs)

    monkeypatch.setattr(verify, "verify_command_results_outcome", spy_classify)
    policy = replace(
        wt_policy(),
        verify=VerifyPolicy(commands=(_file_exists_cmd(marker.as_posix()),)),
    )
    engine, _ = make_engine(project, [dev_with_marker], policy=policy)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    unit_root = mounted["root"]
    assert unit_root != project.repo_root.resolve()
    assert not (project.repo_root / marker).exists()
    (dev_record,) = [
        entry
        for entry in engine.journal.entries()
        if entry["kind"] == "verify-command-result" and entry["verification_stage"] == "dev"
    ]
    assert dev_record["returncode"] == 0
    assert classified and all(cwd == unit_root for cwd in classified)


def test_verify_reuse_skip_gate_reuses_the_dev_pass_inside_the_unit_worktree(project, monkeypatch):
    """`[verify] reuse_unchanged` (#1002) under worktree isolation: the green dev
    pass stands in for the skip-review gate's own run, exactly as in the base
    engine (`test_verify_reuse_skip_gate_reuses_the_dev_pass` in test_engine.py).

    The two halves of a token are read from different seams — the mint keys on
    `Engine.workspace.root`, the gate recomputes from the verifier's
    `paths.repo_root` — so isolation is where they could disagree. One command
    pass, one `verify-pass-reused` row joining back to dev pass 1, and NO
    `verify-reuse-declined` row: in particular no `policy-mismatch`, which pins
    that the cwd half of the key resolves to the same root on both sides inside
    the unit worktree, and no `tree-mismatch`, which pins that nothing the engine
    writes between the dev pass and the gate (board mirror, run state) moves the
    fingerprint. Every fingerprint read is taken inside the unit worktree, never
    the main checkout; the story still merges back.

    Ablation: key the mint on `self.paths.repo_root` (the main checkout) in
    `Engine._mint_verify_reuse` and the gate declines `policy-mismatch`, running
    the commands a second time."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    mounted: dict[str, Path] = {}
    base_effect = wt_dev_effect(project, "1-1-a", followup_review=False)

    def dev(spec):
        mounted["root"] = session_checkout_root(project, spec.cwd).resolve()
        return base_effect(spec)

    ran: list[Path] = []
    real_run = verify.run_verify_commands

    def counting_run(policy, cwd):
        ran.append(Path(cwd).resolve())
        return real_run(policy, cwd)

    fingerprinted: list[Path] = []
    real_fingerprint = verify.worktree_fingerprint

    def spy_fingerprint(repo):
        fingerprinted.append(Path(repo).resolve())
        return real_fingerprint(repo)

    monkeypatch.setattr(verify, "run_verify_commands", counting_run)
    monkeypatch.setattr(verify, "worktree_fingerprint", spy_fingerprint)
    policy = replace(wt_policy(), verify=VerifyPolicy(commands=(_OK,), reuse_unchanged=True))
    engine, _ = make_engine(project, [dev], policy=policy)
    head_before = rev_parse_head(project.project)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    unit_root = mounted["root"]
    assert unit_root != project.repo_root.resolve()
    assert ran == [unit_root]  # one command pass, run in the unit worktree
    passes = {
        (e["verification_stage"], e["verification_sequence"])
        for e in engine.journal.entries()
        if e["kind"] == "verify-command-result"
    }
    assert passes == {("dev", 1)}
    declines = [e for e in engine.journal.entries() if e["kind"] == "verify-reuse-declined"]
    assert not declines, [d.get("decline") for d in declines]
    (row,) = [e for e in engine.journal.entries() if e["kind"] == "verify-pass-reused"]
    assert (row["story_key"], row["reused_stage"], row["reused_sequence"]) == ("1-1-a", "dev", 1)
    # mint before + after the dev pass, then the gate's own read: all in the unit
    assert len(fingerprinted) == 3
    assert all(path == unit_root for path in fingerprinted)
    # the reused gate let the unit commit and merge back onto the target branch
    assert rev_parse_head(project.project) != head_before
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert "unit-merged" in journal_kinds(engine)


def test_verify_reuse_reuses_with_an_unpopulated_submodule_inside_the_unit_worktree(
    project, tmp_path, monkeypatch
):
    """A unit worktree leaves every submodule unpopulated (an empty directory at
    the gitlink path). That pins the gitlink as `(path, None, None)` rather than
    refusing, so the dev pass mints a token and the skip-review gate reuses it:
    one command pass, no decline, and the story merges back."""
    origin = tmp_path / "sub-origin"
    origin.mkdir()
    git(origin, "init", "-q")
    (origin / "payload.txt").write_text("submodule payload\n")
    git(origin, "add", "payload.txt")
    git(origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "sub")
    repo = project.project
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), "module")
    git(repo, "commit", "-q", "-m", "add populated submodule")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    mounted: dict[str, Path] = {}
    base_effect = wt_dev_effect(project, "1-1-a", followup_review=False)

    def dev(spec):
        mounted["root"] = session_checkout_root(project, spec.cwd).resolve()
        return base_effect(spec)

    ran: list[Path] = []
    real_run = verify.run_verify_commands

    def counting_run(policy, cwd):
        ran.append(Path(cwd).resolve())
        return real_run(policy, cwd)

    fingerprints: list[tuple[Path, verify.TreeFingerprint]] = []
    real_fingerprint = verify.worktree_fingerprint

    def spy_fingerprint(repo):
        fp = real_fingerprint(repo)
        fingerprints.append((Path(repo).resolve(), fp))
        return fp

    monkeypatch.setattr(verify, "run_verify_commands", counting_run)
    monkeypatch.setattr(verify, "worktree_fingerprint", spy_fingerprint)
    policy = replace(wt_policy(), verify=VerifyPolicy(commands=(_OK,), reuse_unchanged=True))
    engine, _ = make_engine(project, [dev], policy=policy)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    unit_root = mounted["root"]
    assert unit_root != project.repo_root.resolve()
    assert ran == [unit_root]
    declines = [e for e in engine.journal.entries() if e["kind"] == "verify-reuse-declined"]
    assert not declines, [(d.get("decline"), d.get("detail")) for d in declines]
    assert len([e for e in engine.journal.entries() if e["kind"] == "verify-pass-reused"]) == 1
    assert len(fingerprints) == 3
    for root, fp in fingerprints:
        assert root == unit_root
        assert fp.submodules == (("module", None, None),)
    assert "unit-merged" in journal_kinds(engine)


def test_prior_dispatch_does_not_block_fresh_mounted_spec_binding(project):
    """A none-to-worktree re-drive relocates accepted input, then replaces old authority."""
    rel = "_bmad-output/implementation-artifacts/accepted-rearm.md"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"ignored accepted bytes\n")
    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    old_dispatch = str(project.project / ".bmad-loop" / "runs" / "old" / "spec.md")
    old_snapshot = b"prior dispatch bytes\x00"
    task = StoryTask(
        "1-1-a",
        1,
        spec_file=str(accepted),
        dispatched_spec_file=old_dispatch,
        dispatched_spec_snapshot=old_snapshot,
    )
    engine.state.tasks[task.story_key] = task
    observed: dict[str, object] = {}

    def bind_fresh_attempt(current):
        observed["prior_path"] = current.dispatched_spec_file
        observed["prior_snapshot"] = current.dispatched_spec_snapshot
        engine._bind_dispatched_spec_for_attempt(current)
        observed["accepted"] = current.spec_file
        observed["bound"] = current.dispatched_spec_file
        observed["snapshot"] = current.dispatched_spec_snapshot
        observed["root"] = engine.workspace.root
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, bind_fresh_attempt)

    mounted_root = observed["root"]
    assert isinstance(mounted_root, Path)
    assert observed["prior_path"] == old_dispatch
    assert observed["prior_snapshot"] == old_snapshot
    assert observed["accepted"] == rel
    assert observed["bound"] == str(mounted_root / rel)
    assert observed["snapshot"] == b"ignored accepted bytes\n"


def test_relocated_accepted_spec_disappearance_does_not_bind_fallback(project):
    """A normalized absolute spec keeps its exact project-path authority.

    Ablation: resolve the seed through the ordinary relative fallback and omit
    the mounted-file gate; the nested fallback is bound after the accepted source
    disappears between normalization and seeding.
    """
    from bmad_loop.engine import RunPaused

    rel = "_bmad-output/implementation-artifacts/accepted-race.md"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted operator bytes\n")
    fallback = project.implementation_artifacts / rel
    fallback.parent.mkdir(parents=True, exist_ok=True)
    fallback.write_bytes(b"unrelated fallback bytes\n")
    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    real_open = engine._worktree_flow._open_unit_workspace

    def open_then_remove_source(*args, **kwargs):
        unit = real_open(*args, **kwargs)
        accepted.unlink()
        return unit

    engine._worktree_flow._open_unit_workspace = open_then_remove_source
    drove: list[bool] = []

    with pytest.raises(RunPaused, match="accepted spec.*disappeared"):
        engine._run_isolated(task, lambda _task: drove.append(True))

    assert drove == []
    assert task.phase == Phase.ESCALATED


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_relocated_accepted_spec_escaping_the_mount_does_not_bind_an_outside_file(
    project, tmp_path
):
    """A probe that leaves the unit is not delivery, however file-shaped it reads.

    The accepted spec's parent is a real directory in the main checkout but a
    committed OUTWARD symlink in the commit the fresh worktree is cut from, so
    `_accepted_spec_seed` refuses on its own containment arm. Since DW-104 the rel
    is nominated into `seed_files` anyway and therefore NAMED in
    `worktree-seed-dropped` — `provision_worktree` re-derives `dst`, sees it escape
    and copies nothing, and `worktree_seed_undelivered` reports the same rel from
    its own containment arm. (Before that widening this refusal journalled nothing
    at all, which is what DW-104 was.) The escalation is unchanged: the mounted
    probe is still the guard that stops the bind, and file-ness alone follows the
    link to an unrelated external artifact and reads as delivered.

    Ablation: drop the containment clause at that probe (or the whole condition)
    and the unit dispatches, bound to the outside file instead of escalating.

    No `accepted-spec-delivery-unreachable` here: this is the RELOCATED leg, and it
    escalates. Stated as an OBSERVATION, not as a graded claim — the ablation does
    not exist for it. Deleting the `if not accepted_spec_relocated:` gate at the
    call site leaves this row green, because the escalation above raises
    `RunPaused` before control ever reaches that call. The gate is belt-and-braces
    over a probe that would answer the same way anyway, and the only shape that
    could tell the two apart is a main checkout whose own symlinks make the
    locator's rel differ from `task.spec_file`. What this row does grade is the
    absence a reader would otherwise have to take on trust: a relocated unit that
    escalates leaves exactly one advisory RECORD — none — alongside the
    `worktree-seed-dropped` entry the seed refusal still emits.
    """
    from bmad_loop.engine import RunPaused

    rel_dir = "_bmad-output/accepted-elsewhere"
    rel = f"{rel_dir}/escape.md"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.md").write_bytes(b"unrelated external bytes\n")
    link = project.project / rel_dir
    link.symlink_to(outside, target_is_directory=True)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # The commit keeps the outward symlink, so the fresh worktree materializes the
    # escape; only the main checkout gets the real directory holding the accepted
    # artifact, which is what lets the absolute spelling normalize in the first place.
    link.unlink()
    link.mkdir()
    accepted = project.project / rel
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    drove: list[bool] = []

    with pytest.raises(RunPaused, match="accepted spec.*disappeared"):
        engine._run_isolated(task, lambda _task: drove.append(True))

    assert drove == []
    assert task.phase == Phase.ESCALATED
    assert (outside / "escape.md").read_bytes() == b"unrelated external bytes\n"
    # the refused rel is now NAMED rather than silently dropped, and nothing was
    # written outside the mount to make that naming possible
    assert rel in _dropped_seed_entries(engine)
    assert _undelivered_records(engine) == []


def _fault_read_bytes(monkeypatch, faults) -> None:
    """Make ``read_bytes`` raise for the paths ``faults`` selects; others read on.

    A selective monkeypatch rather than `chmod`, for `conftest.fault_read_text`'s
    reason: chmod is a no-op for root and carries no read bit on Windows, so the
    fault would silently not fire on half the CI matrix — and a probe that never
    faults grades nothing. Takes a PREDICATE because one of the two copies this
    grades — the mount's — lives under a worktree path the test cannot name until
    the run has already provisioned it.
    """
    real = Path.read_bytes

    def fake(self, *a, **kw):
        if faults(self):
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_bytes", fake)


def _fault_is_file(monkeypatch, faults) -> list[Path]:
    """Make ``Path.is_file`` raise EACCES for the paths ``faults`` selects.

    The existence-probe twin of :func:`_fault_read_bytes`, and a selective
    monkeypatch for the same stated reason: `chmod` is a no-op for root and carries
    no read bit on Windows, so the fault would silently not fire on half the CI
    matrix. EACCES is the errno that separates a RAW probe from ``install._is_file``
    on the interpreters where the raw probe raises at all: on Python <=3.13
    ``Path.is_file`` raises it while folding ENOENT/ENOTDIR/EBADF/ELOOP to false. On
    3.14 the raw probe folds EACCES too (``install._is_file``'s docstring records
    the split), which is exactly why the fault is injected rather than staged on a
    real filesystem — a `chmod` fixture would grade nothing on half the matrix.

    Returns the list of paths actually faulted, in call order. Every caller asserts
    on it: these predicates are path-identity based, so a change in how the locator
    spells either end (different resolve strictness, a normalized mount root) would
    quietly stop matching, and the row would go green while grading nothing.
    """
    real = Path.is_file
    faulted: list[Path] = []

    def fake(self, *a, **kw):
        if faults(self):
            faulted.append(Path(self))
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "is_file", fake)
    return faulted


def _superseded_records(engine):
    return [
        entry
        for entry in engine.journal.entries()
        if entry["kind"] == "accepted-spec-write-unreachable"
    ]


def _undelivered_records(engine):
    return [
        entry
        for entry in engine.journal.entries()
        if entry["kind"] == "accepted-spec-delivery-unreachable"
    ]


def _dropped_seed_entries(engine) -> list[str]:
    return [
        rel
        for entry in engine.journal.entries()
        if entry["kind"] == "worktree-seed-dropped"
        for rel in entry["entries"]
    ]


def _defer_reading_mount(engine, rel: str, seen: list[bytes]):
    def drive(current):
        seen.append((engine.workspace.root / rel).read_bytes())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    return drive


def test_mount_superseding_an_uncommitted_accepted_spec_warns_and_still_dispatches(project):
    """The approval gate's residue, warned about rather than written (DW-101).

    `pause_after_spec` hands the operator a spec that is uncommitted BY
    CONSTRUCTION. A re-drive's fresh mount is a checkout of a commit, so for a
    TRACKED artifacts dir it delivers the pre-approval bytes, `_accepted_spec_seed`
    skips (its destination exists) and the `accepted_delivered` probe passes on
    existence + containment alone — the corrections are silently superseded.

    Ablation: delete the byte comparison in `_warn_accepted_spec_superseded`
    (return before it) and this test FAILS — an existence-only probe is green for
    every reason the mounted file could be there, which is the whole defect.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-tracked.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    # No trailing newline: the mount is a git CHECKOUT, and under Git-for-Windows'
    # system `core.autocrlf=true` (which conftest deliberately leaves reachable) a
    # committed LF would come back CRLF. The newline is not load-bearing here.
    accepted.write_bytes(b"pre-approval bytes")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # what the operator corrected at the gate, still uncommitted
    accepted.write_bytes(b"operator corrections\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    (record,) = _superseded_records(engine)
    assert record["story_key"] == "1-1-a"
    # the MAIN-CHECKOUT path — the file the operator has to commit — and the branch
    # to commit it on, not the mount's copy and not the base
    assert record["spec_file"] == str(accepted.resolve())
    assert record["target_branch"] == "main"
    assert record["compared"] is True
    # advisory only: the unit still dispatched — and what it read is the MOUNT's
    # copy, still the committed pre-approval bytes, so the warning did not repair
    # what it reported. That is deliberate: a dirty TRACKED file inside the mount is
    # not covered by the worktree-scoped exclude fold, so `finalize_commit`'s
    # `git add -A` would fold the operator's in-progress edits into the story commit.
    assert seen == [b"pre-approval bytes"]
    # and the main checkout still holds the operator's corrections, untouched
    assert accepted.read_bytes() == b"operator corrections\n"


def test_byte_identical_accepted_spec_delivery_journals_no_warning(project):
    """A committed spec the mount reproduces exactly is no loss, so no record."""
    rel = "_bmad-output/implementation-artifacts/accepted-committed.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    # No trailing newline: the mount is a git CHECKOUT, and under Git-for-Windows'
    # system `core.autocrlf=true` (which conftest deliberately leaves reachable) a
    # committed LF would come back CRLF. The newline is not load-bearing here.
    accepted.write_bytes(b"accepted and committed")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    assert seen == [b"accepted and committed"]
    assert _superseded_records(engine) == []


def test_accepted_spec_differing_only_in_line_endings_journals_no_warning(project):
    """CRLF in the mount against LF in the main checkout is not a lost correction.

    The mount is a git CHECKOUT: under Git-for-Windows' system `core.autocrlf=true`
    an LF-authored spec comes back CRLF there while the main checkout keeps the LF
    bytes the spec writer laid down. Git folds that difference away on the next
    commit, so the record must not report it. Provoked here without autocrlf by
    COMMITTING the spec as CRLF — a checkout delivers the committed bytes verbatim —
    and leaving the LF spelling of the same text uncommitted in the main checkout;
    under autocrlf the commit normalizes and the checkout re-expands, which lands
    the same two spellings on the two sides.

    Ablation: compare raw bytes in `_warn_accepted_spec_superseded` and this
    journals a `compared: true` record for a spec nobody corrected.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-crlf.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted text\r\nsecond line\r\n")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted.write_bytes(b"accepted text\nsecond line\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    # premise: the two sides really do differ as bytes, and only in line endings
    assert seen == [b"accepted text\r\nsecond line\r\n"]
    assert accepted.read_bytes() == b"accepted text\nsecond line\n"
    assert _superseded_records(engine) == []


def test_a_lone_cr_in_the_accepted_spec_still_counts_as_a_correction(project):
    """Only CRLF folds. A bare CR is a byte git would commit, so it is reported —
    the normalization must not widen into "ignore all carriage returns"."""
    rel = "_bmad-output/implementation-artifacts/accepted-lone-cr.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted text")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted.write_bytes(b"accepted\rtext")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    assert seen == [b"accepted text"]
    (record,) = _superseded_records(engine)
    assert record["compared"] is True


def test_seeded_accepted_spec_journals_no_supersede_warning(project):
    """The seed's own case: a gitignored spec the checkout cannot carry.

    `_accepted_spec_seed` lays the operator's bytes into the mount before this
    probe runs, so the comparison it then makes is against the file the seed just
    wrote. Nothing was superseded and nothing is journalled — the warning must not
    fire on the leg the seed already fixes.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-seeded.md"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    assert seen == [b"accepted operator bytes\n"]
    assert _superseded_records(engine) == []


def test_unreadable_main_accepted_spec_warns_with_compared_false(project, monkeypatch):
    """A probe that cannot READ cannot prove the mount carries the operator's bytes.

    The MAIN-checkout half of the matrix's "either copy" row. The bytes are
    identical here, so an unfaulted run journals nothing — the record exists purely
    because the comparison could not be made, which is what `compared: false` says.
    No exception escapes `run_isolated`: the unit still dispatches.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-unreadable.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted and committed\n")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    drove: list[bool] = []
    _fault_read_bytes(monkeypatch, lambda path: path == accepted.resolve())

    def drive(current):
        drove.append(True)
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    (record,) = _superseded_records(engine)
    assert record["spec_file"] == str(accepted.resolve())
    assert record["target_branch"] == "main"
    assert record["compared"] is False
    assert drove == [True]


def test_accepted_spec_outside_the_project_journals_no_supersede_warning(project, tmp_path):
    """Nothing to supersede: the locator answers only for a project-local spec.

    Two shapes in one run, because both reach `_accepted_spec_pair`'s first arm and
    both must stay silent. An EXTERNAL absolute spec keeps its spelling through
    `relativize_project_local_accepted_spec` (it is outside the project, so the
    mount already reads that very file), and a spec-less task has no path to
    compare at all — the shape most of this suite dispatches in.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    external = tmp_path / "outside-spec.md"
    external.write_bytes(b"external accepted bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"

    def defer(current):
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    for key, spec in (("1-1-a", str(external)), ("1-1-b", "")):
        task = StoryTask(key, 1, spec_file=spec)
        engine.state.tasks[task.story_key] = task
        engine._run_isolated(task, defer)

    assert _superseded_records(engine) == []
    assert external.read_bytes() == b"external accepted bytes\n"
    # and neither shape is the delivery record's business either: an absolute
    # spelling and an empty one both leave the locator all-None WITHOUT `faulted`,
    # which is the state that separates "no claim here" from "a fault was
    # swallowed". Ablation: fire the record whenever the mount cannot prove
    # delivery (drop the `ends.relative is None and not ends.faulted` return) and
    # this row reddens with two records for two specs this path never owned.
    assert _undelivered_records(engine) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_relative_accepted_spec_resolving_outside_the_project_journals_nothing(project, tmp_path):
    """The third out-of-project shape, and the one only the locator can tell apart.

    A RELATIVE spelling is not automatically this path's business: resolved through
    a symlinked directory it can land under a shared artifacts tree outside the
    project, which the mount reads directly and which no seed may copy. The locator
    answers `source` set / `relative` None for it — deliberately NOT `faulted`, so
    the delivery record stays silent even though the mount plainly does not carry
    the file.

    Ablation: fold the source-outside-the-project arm of `_accepted_spec_pair` into
    its fault arm (return `faulted=True` there) and this row reddens with an
    `accepted-spec-delivery-unreachable` naming a spec the project never owned.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    outside = tmp_path / "shared-artifacts"
    outside.mkdir()
    (outside / "shared-spec.md").write_bytes(b"external accepted bytes\n")
    link = project.project / "linked-artifacts"
    link.symlink_to(outside, target_is_directory=True)

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    # relative on purpose: `accepted_spec_relocated` stays False, so the advisory
    # probe actually runs rather than being skipped by the relocated gate
    task = StoryTask("1-1-a", 1, spec_file="linked-artifacts/shared-spec.md")
    engine.state.tasks[task.story_key] = task
    drove: list[bool] = []

    def drive(current):
        drove.append(True)
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    assert drove == [True]
    assert _undelivered_records(engine) == []
    assert _superseded_records(engine) == []
    assert (outside / "shared-spec.md").read_bytes() == b"external accepted bytes\n"


def test_unreadable_mounted_accepted_spec_warns_with_compared_false(project, monkeypatch):
    """The MOUNT half of the matrix's "either copy" row.

    `source.read_bytes() == destination.read_bytes()` short-circuits nothing on the
    left, but the two reads are separate syscalls and only the second one touches
    the mount — so a fault on the main-checkout copy (the sibling test) never
    reaches the destination read at all, and the mount-side leg needs its own row.

    Ablation: narrow the comparison's `except` to the source read alone and this
    reddens with a PermissionError out of `run_isolated`, which is the "no
    filesystem fault may raise out of this path" clause failing.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-mount-unreadable.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted and committed\n")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    drove: list[bool] = []
    # every copy of this rel EXCEPT the main checkout's — i.e. the one the mount
    # carries, whose path the test cannot name until provisioning has run
    main_copy = accepted.resolve()
    _fault_read_bytes(monkeypatch, lambda path: path.name == accepted.name and path != main_copy)

    def drive(current):
        drove.append(True)
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    (record,) = _superseded_records(engine)
    assert record["spec_file"] == str(main_copy)
    assert record["compared"] is False
    assert drove == [True]


def test_project_relative_accepted_spec_superseded_by_the_mount_warns(project):
    """The leg the call site is UNGATED for: a spec already spelled relative.

    `relativize_project_local_accepted_spec` has nothing to do here, so
    `accepted_spec_relocated` is False, the `accepted_delivered` escalation above is
    skipped — and the loss is identical, because the mount still delivers the
    committed bytes over the operator's uncommitted corrections. This is also the
    spelling a resume PERSISTS, so it is the shape a re-drive actually arrives in.

    Ablation: re-gate the `_warn_accepted_spec_superseded` call under
    `if accepted_spec_relocated:` and this test FAILS while every other row in this
    group stays green — they all pass an absolute `spec_file`.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-relative.md"
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    # No trailing newline: the mount is a git CHECKOUT, and under Git-for-Windows'
    # system `core.autocrlf=true` (which conftest deliberately leaves reachable) a
    # committed LF would come back CRLF. The newline is not load-bearing here.
    accepted.write_bytes(b"pre-approval bytes")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted.write_bytes(b"operator corrections\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    engine._run_isolated(task, _defer_reading_mount(engine, rel, seen))

    (record,) = _superseded_records(engine)
    # resolved to the main-checkout ABSOLUTE path even though the task spelled it
    # relative — the record has to name the file the operator must commit
    assert record["spec_file"] == str(accepted.resolve())
    assert record["target_branch"] == "main"
    assert record["compared"] is True
    assert seen == [b"pre-approval bytes"]
    # The DELIVERY control for the same call site: this is the one leg where both
    # advisory probes run (relative spelling, so `accepted_spec_relocated` is False),
    # and the mount PROVES delivery — wrong bytes, but present and contained. The
    # delivery record must not fire on a loss that is not its own.
    # Ablation: drop the `if delivered: return` arm in
    # `_warn_accepted_spec_undelivered` and this row reddens.
    assert _undelivered_records(engine) == []


def test_unprobeable_main_accepted_spec_seeds_nothing_instead_of_raising(project, monkeypatch):
    """The MAIN-checkout conjunct of the seed's existence arm, `not _is_file(source)`.

    `_accepted_spec_seed`'s call site sits outside every `except` in
    `run_isolated`, so a probe that RAISES kills the whole run rather than
    allowing dispatch to continue. On Python <=3.13 a raw `Path.is_file` raises EACCES where
    `install._is_file` folds it to the answer a copier already understands: there
    are no bytes to promise, so seed nothing.

    The fault is INJECTED at this one arm, and that is not a convenience — it is
    the only way to reach it. A merely unsearchable parent never gets here on any
    interpreter: `_accepted_spec_pair` resolves the source `strict=True`, which
    raises first and folds the pair to None (measured on 3.13 and 3.14). What this
    row grades is therefore the arm's totality against the faults that CAN reach
    it — a TOCTOU between the locator's resolve and this stat, or a non-EACCES
    OSError — not the unsearchable-parent story, which lands on the mount arm
    below.

    Ablation: restore `source.is_file()` on the left conjunct and this row reddens
    with a `PermissionError` escaping `run_isolated`, while the mount-side row
    below stays green.

    The BARE BASENAME spelling is load-bearing, not incidental. `_accepted_spec_pair`
    resolves a relative spec through `verify.resolve_spec_path`, whose own
    `candidate.is_file()` is raw and sits inside the locator's `except OSError` — so
    spelling the full project-relative rel points that probe at this very path, the
    locator folds to None first, and the seed returns `()` no matter which probe its
    existence arm uses. A basename makes `resolve_spec_path` probe
    `project/<basename>` (absent, unfaulted) and fall back to the
    implementation-artifacts copy UNPROBED, so the seed's own arm is the first
    thing to touch the faulted path. Re-spell this as the full rel and the row
    goes green against the bug it is here to pin.
    """
    name = "accepted-source-unprobeable.md"
    rel = f"_bmad-output/implementation-artifacts/{name}"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    # RELATIVE on purpose: `accepted_spec_relocated` stays False, so the
    # `accepted_delivered` escalation cannot mask an unseeded mount with a pause.
    task = StoryTask("1-1-a", 1, spec_file=name)
    engine.state.tasks[task.story_key] = task
    main_copy = accepted.resolve()
    faulted = _fault_is_file(monkeypatch, lambda path: path == main_copy)
    mounted: list[bool] = []

    def drive(current):
        mounted.append((engine.workspace.root / rel).exists())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    # the fault really fired, and only on the arm this row means to grade
    assert set(faulted) == {main_copy}
    # the unit dispatched, ran to its own terminal phase and was neither escalated
    # nor paused — `run_isolated` returning at all is what says no fault escaped it
    assert mounted == [False]
    assert task.phase == Phase.DEFERRED
    assert "story-escalated" not in journal_kinds(engine)
    # grades only that the DW-101 warning neither fired nor raised; it cannot
    # distinguish a seed outcome, since the same faulted probe returns it early
    assert _superseded_records(engine) == []
    # DW-115: `mounted == [False]` above IS the defect — the unit dispatched against
    # a mount lacking the operator's spec, un-escalated, and until this record
    # nothing in the journal named why. No gate on this leg can see it: the
    # `accepted_delivered` escalation is skipped for a relative spelling, and the rel
    # never reaches `worktree-seed-dropped` because the seed's source arm folded its
    # fault to "no bytes to promise" and nominated nothing. `located` is TRUE — the
    # LOCATOR resolved the rel; it was the seed's existence arm that faulted.
    #
    # Ablation: delete the `self.journal.append` in
    # `_warn_accepted_spec_undelivered` and this row reddens while every silent
    # control stays green.
    (unreachable,) = _undelivered_records(engine)
    assert unreachable["story_key"] == "1-1-a"
    # the MAIN-CHECKOUT path, matching the DW-101 record's spelling: both name the
    # file the operator has to look at, never the mount's missing copy
    assert unreachable["spec_file"] == str(main_copy)
    assert unreachable["target_branch"] == "main"
    assert unreachable["located"] is True


def test_unprobeable_mounted_accepted_spec_folds_to_absent_instead_of_raising(project, monkeypatch):
    """The MOUNT conjunct of the same arm, `_is_file(destination)`.

    The two probes are separate syscalls and the left one answers true here, so
    the source-side fault above never reaches this one — the conjunct needs its own
    row. This is also the arm an unsearchable parent genuinely lands on: the
    locator resolves the destination `strict=False`, which can leave an inaccessible
    suffix unresolved. Other resolution failures can still fold the pair to None.

    What is graded is the FOLD, not delivery: an unprobeable destination answers
    ABSENT, so the rel is named and no exception escapes `run_isolated`. Whether
    the operator's bytes then arrive is decided downstream by the seed loop's
    `install._occupied`, which probes `exists()` — and under a REAL unsearchable
    parent that raises too on <=3.13, folding to "occupied", so the loop would skip
    the copy and journal `worktree-seed-skipped`. Delivery is asserted here only
    because the injected fault is scoped to `Path.is_file`, leaving `exists()`
    honest; it pins the arm's fold, not a promise about a real EACCES mount.

    Ablation: restore `destination.is_file()` on the right conjunct and this row
    reddens with a `PermissionError` escaping `run_isolated`, while the
    source-side row above stays green.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-mount-unprobeable.md"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    # every copy of this rel EXCEPT the main checkout's — i.e. the one the mount
    # carries, whose path the test cannot name until provisioning has run. The
    # predicate is deliberately broader than that one path; the assertion below is
    # what pins the fault to exactly the mount's copy.
    main_copy = accepted.resolve()
    faulted = _fault_is_file(
        monkeypatch,
        lambda path: path.name == accepted.name and path not in (main_copy, accepted),
    )
    seen: list[bytes] = []
    mounts: list[Path] = []

    def drive(current):
        mounts.append(engine.workspace.root)
        seen.append((engine.workspace.root / rel).read_bytes())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    # the fault fired on exactly the mount's copy of the rel, and nowhere else
    (mount,) = mounts
    assert set(faulted) == {(mount / rel).resolve()}
    assert seen == [b"accepted operator bytes\n"]
    assert task.phase == Phase.DEFERRED
    assert "story-escalated" not in journal_kinds(engine)
    # grades only that the DW-101 warning neither fired nor raised; it cannot
    # distinguish a seed outcome, since the same faulted probe returns it early
    assert _superseded_records(engine) == []
    # The advisory delivery record DOES fire here, and correctly so: the injected
    # fault is scoped to `Path.is_file`, which is the very probe that would prove
    # delivery, so the record's own arm cannot prove it either. "Cannot prove" is
    # what the record says — an unprovable delivery is exactly what it is for — and
    # it stays advisory: the unit read the operator's bytes and ran to DEFERRED.
    (unreachable,) = _undelivered_records(engine)
    assert unreachable["located"] is True


def test_unresolvable_accepted_spec_records_the_swallowed_locator_fault(project, monkeypatch):
    """The locator's OWN `except`, which is the second mouth of DW-115's silence.

    `_accepted_spec_pair` resolves the source `strict=True` inside a
    `except (OSError, RuntimeError, ValueError)`. A real filesystem fault there —
    the #529/#536 WSL UNC shape this stub reproduces — is swallowed, and the seed
    returns `()` byte-identically to "this spelling is not ours". The mount then
    lacks the operator's spec, the relative spelling skips the `accepted_delivered`
    escalation, and the unit dispatches against the bare story key.

    `located` is FALSE here, and that is the whole reason the discriminator exists:
    it separates a fault the locator swallowed (no rel was ever derived) from the
    unprobeable-source row above, where the rel WAS derived and only the seed's
    existence arm folded. Same record, two different remedies.

    Ablation: return `_AcceptedSpecEnds()` instead of `_AcceptedSpecEnds(faulted=True)`
    from that `except` and this row reddens — the record's entry condition is
    `faulted`, since a rel-less all-None locator result is otherwise exactly the
    spelling this path has no claim on.
    """
    rel = "_bmad-output/implementation-artifacts/accepted-unresolvable.md"
    ignore_before_commit(project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    accepted = project.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    # RELATIVE on purpose: `accepted_spec_relocated` stays False, so no escalating
    # gate can mask the silent dispatch this row is here to name.
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    # after every expectation is computed: the stub raises for this exact spelling
    refuse_to_resolve(monkeypatch, project.project / rel)
    mounted: list[bool] = []

    def drive(current):
        mounted.append((engine.workspace.root / rel).exists())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    # the fault did not escape `run_isolated`, and nothing escalated
    assert mounted == [False]
    assert task.phase == Phase.DEFERRED
    assert "story-escalated" not in journal_kinds(engine)
    assert _superseded_records(engine) == []
    (unreachable,) = _undelivered_records(engine)
    assert unreachable["story_key"] == "1-1-a"
    # no `source` to name, so the record falls back to the project-anchored spelling
    assert unreachable["spec_file"] == str(project.project / rel)
    assert unreachable["target_branch"] == "main"
    assert unreachable["located"] is False


def test_missing_accepted_spec_records_the_unresolvable_locator_arm(project):
    """The ordinary shape of `located: false` — no injected fault at all.

    `_accepted_spec_pair` resolves the source `strict=True` inside one
    `except (OSError, RuntimeError, ValueError)`, so a spelling that simply is not
    there lands on the same arm a swallowed filesystem fault does. That is why the
    record's `located: false` is documented as "the locator could not resolve the
    spec at all" rather than as a fault: from inside that `except` the two causes
    are indistinguishable, and the record claims only what it can tell.

    A missing accepted spec is not a hypothetical: a re-drive whose artifacts dir
    was cleaned, or a task carrying a spelling from a tree that has moved, arrives
    exactly here — the unit dispatches against the bare story key with nothing in
    the journal naming the spec it was supposed to read.

    Ablation: return `_AcceptedSpecEnds()` rather than `faulted=True` from the
    locator's source-resolve `except`, and this row
    reddens with no record for a spec the mount plainly lacks. The
    `resolving_outside_the_project` row above is the control that keeps the widened
    `faulted` arm from swallowing spellings this path has no claim on.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    rel = "_bmad-output/implementation-artifacts/accepted-never-written.md"

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    # relative on purpose: `accepted_spec_relocated` stays False, so no escalating
    # gate can mask the silent dispatch
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    mounted: list[bool] = []

    def drive(current):
        mounted.append((engine.workspace.root / rel).exists())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    assert mounted == [False]
    assert task.phase == Phase.DEFERRED
    assert "story-escalated" not in journal_kinds(engine)
    (unreachable,) = _undelivered_records(engine)
    assert unreachable["spec_file"] == str(project.project / rel)
    assert unreachable["target_branch"] == "main"
    assert unreachable["located"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("outside_present", [True, False])
def test_project_relative_accepted_spec_escaping_the_mount_is_dropped_and_recorded(
    project, tmp_path, outside_present
):
    """DW-104's own leg: the containment refusal with NO escalating gate above it.

    Same shape as the relocated row further up — the accepted spec's parent is a
    real directory in the main checkout and a committed OUTWARD symlink in the
    commit the worktree is cut from — but the task already spells `spec_file`
    relative, which is the spelling a resume PERSISTS. `accepted_spec_relocated` is
    therefore False, the `accepted_delivered` escalation is skipped, and until
    DW-104 the whole loss was silent: `_accepted_spec_seed` refused on the
    locator's containment arm and the rel reached no journal at all.

    Both halves of the fix are graded here. The rel is now nominated into
    `seed_files`, which is safe only because `provision_worktree` re-derives `dst`
    and `continue`s on its own containment check — so `worktree_seed_undelivered`
    names it in `worktree-seed-dropped` while NOTHING is written outside the mount.
    And the advisory record fires, because file-ness at the mounted probe follows
    the outward link to an unrelated external artifact and so cannot prove
    delivery.

    Ablation for the seed half: return `()` from `_accepted_spec_seed` on
    `destination is None` and the `worktree-seed-dropped` assertion reddens while
    the record still fires. Ablation for the containment clause: drop it from the
    new probe and the record assertion reddens while the drop stays green.
    """
    rel_dir = "_bmad-output/relative-accepted-elsewhere"
    rel = f"{rel_dir}/escape.md"
    outside = tmp_path / "outside"
    outside.mkdir()
    if outside_present:
        (outside / "escape.md").write_bytes(b"unrelated external bytes\n")
    link = project.project / rel_dir
    link.symlink_to(outside, target_is_directory=True)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # the commit keeps the outward symlink, so the fresh worktree materializes the
    # escape; only the main checkout gets the real directory holding the artifact
    link.unlink()
    link.mkdir()
    accepted = project.project / rel
    accepted.write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    drove: list[bool] = []

    def drive(current):
        drove.append(True)
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    # advisory throughout: the unit dispatched and reached its own terminal phase
    assert drove == [True]
    assert task.phase == Phase.DEFERRED
    assert "story-escalated" not in journal_kinds(engine)
    assert rel in _dropped_seed_entries(engine)
    (unreachable,) = _undelivered_records(engine)
    assert unreachable["spec_file"] == str(accepted.resolve())
    assert unreachable["target_branch"] == "main"
    # the locator DID derive the rel — the refusal was containment, not a fault
    assert unreachable["located"] is True
    # nothing was copied out of the mount to make any of that reporting possible
    if outside_present:
        assert (outside / "escape.md").read_bytes() == b"unrelated external bytes\n"
    else:
        # Ablation: remove provisioning's destination-containment and raw/resolved
        # mismatch guards plus _copy_traversable's target-containment check.
        # The absent-file assertion fails; the occupied-file control stays green.
        assert not (outside / "escape.md").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_accepted_spec_seed_nominates_a_file_but_never_a_directory(project, tmp_path):
    """The seed's existence arm is shared by BOTH branches, nomination included.

    Graded directly on `_accepted_spec_seed` rather than through `_run_isolated`:
    this is the lowest layer that can catch the regression, and the two rows differ
    in exactly one bit — whether the source is a regular file — against one
    identical escaping mount, which an end-to-end row cannot hold that still.

    The mount's artifacts dir is an OUTWARD symlink, so both destinations resolve
    out of the worktree and the locator refuses on containment with its rel known.
    That is the NOMINATION branch, and the file row is the control proving it is
    reached: without the shared `_is_file(source)` arm the directory would be
    nominated the same way, and `provision_worktree` recurses whatever it is handed
    — a refusal that came from an unresolvable mount root rather than a real escape
    would leave it a contained `dst` and copy the whole tree into the mount.

    Ablation: move `if not _is_file(source): return ()` below the
    `if ends.destination is None:` branch and the directory row reddens with the rel
    nominated, while the file control stays green.
    """
    artifacts = project.implementation_artifacts
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "escaping-file.md").write_bytes(b"accepted operator bytes\n")
    (artifacts / "escaping-dir").mkdir()
    (artifacts / "escaping-dir" / "part.md").write_bytes(b"accepted operator bytes\n")

    outside = tmp_path / "outside"
    outside.mkdir()
    mount = tmp_path / "mount"
    (mount / "_bmad-output").mkdir(parents=True)
    (mount / "_bmad-output" / "implementation-artifacts").symlink_to(
        outside, target_is_directory=True
    )

    engine, _ = make_engine(project, [], policy=wt_policy(keep_failed=False))
    flow = engine._worktree_flow

    # control: the containment refusal DOES reach the nomination branch — a regular
    # file with an escaping destination is handed to the copier, which refuses it on
    # its own re-derived containment check (the row above grades that end to end)
    assert flow._accepted_spec_seed(StoryTask("1-1-a", 1, spec_file="escaping-file.md"), mount) == (
        "_bmad-output/implementation-artifacts/escaping-file.md",
    )
    # the guard: same mount, same refusal, directory source — nominated by neither
    assert flow._accepted_spec_seed(StoryTask("1-1-b", 1, spec_file="escaping-dir"), mount) == ()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_missing_upstream_skill_seed_escalates_before_dispatch_and_records_mount(project, tmp_path):
    """A shared install outside the repo passes main's through-link resolution but
    cannot be copied into the worktree. The flow pauses before invoking the adapter,
    with the mount journaled early enough for the operator to inspect it."""
    tree = ".claude/skills"
    ignore_before_commit(project, ".claude/")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    shared_skills = install_build_auto_skill(tmp_path / "shared", tree)
    linked_skill = project.project / tree / DEV_PRIMITIVE_NEW
    linked_skill.parent.mkdir(parents=True)
    linked_skill.symlink_to(shared_skills / DEV_PRIMITIVE_NEW, target_is_directory=True)

    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    attach_profile(adapter)

    summary = engine.run()

    assert summary.paused and adapter.sessions == []
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert f"{tree}/{DEV_PRIMITIVE_NEW}" in (engine.state.paused_reason or "")
    entries = engine.journal.entries()
    kinds = [entry["kind"] for entry in entries]
    assert kinds.index("worktree-opened") < kinds.index("story-escalated")
    opened = next(entry for entry in entries if entry["kind"] == "worktree-opened")
    assert opened["path"] == task.worktree_path
    assert Path(task.worktree_path).is_dir(), "an escalated worktree stays mounted"
    # DW-446: the mount's mint-time identity is recorded with its path and persisted
    minted = os.lstat(task.worktree_path)
    assert task.worktree_identity == (minted.st_dev, minted.st_ino)
    assert load_state(engine.run_dir).tasks["1-1-a"].worktree_identity == (
        minted.st_dev,
        minted.st_ino,
    )


def test_global_only_primitive_with_user_roots_on_does_not_escalate(project, tmp_path, monkeypatch):
    """#770: under `[skills] user_roots` a dev primitive installed only in the
    operator's home (`~/.claude/skills`, which claude loads) is not a seeding gap —
    no worktree carries the home and seeding never copies from it — so the unit
    dispatches instead of escalating, and the exemption is journaled.

    Ablation: drop the user-root `continue` in `base_skills_seed_incomplete` and the
    gate reports `~/.claude/skills/bmad-build-auto` missing from the mount and the
    run pauses before any session."""
    from bmad_loop import skill_locate

    home = tmp_path / "home"
    install_build_auto_skill(home, ".claude/skills")
    monkeypatch.setattr(skill_locate, "user_home", lambda: home)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    policy = replace(wt_policy(), skills=SkillsPolicy(user_roots=True))
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=policy,
    )
    attach_profile(adapter)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, engine.state.paused_reason
    assert "story-escalated" not in journal_kinds(engine)
    rows = [e for e in engine.journal.entries() if e["kind"] == "worktree-skills-user-root"]
    assert rows and rows[0]["story_key"] == "1-1-a"
    assert f"~/.claude/skills/{DEV_PRIMITIVE_NEW}" in rows[0]["entries"]


def _install_short_renderer_case(project, tmp_path, *, renderer_stub):
    """Install a complete primitive beside renderer scripts the seed cannot follow."""
    tree = ".claude/skills"
    ignore_before_commit(project, ".claude/", f"{BMAD_SCRIPTS_SEED_REL}", CENTRAL_CONFIG_REL)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    install_build_auto_skill(project.project, tree, renderer_stub=renderer_stub)
    shared_scripts = tmp_path / "shared-scripts"
    shared_scripts.mkdir()
    (shared_scripts / "render_skill.py").write_text("import config_utils\n", encoding="utf-8")
    (shared_scripts / "config_utils.py").write_text("# config\n", encoding="utf-8")
    scripts_link = project.project / BMAD_SCRIPTS_SEED_REL
    scripts_link.parent.mkdir(parents=True, exist_ok=True)
    scripts_link.symlink_to(shared_scripts, target_is_directory=True)
    central = project.project / CENTRAL_CONFIG_REL
    central.write_text("[core]\n", encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_short_renderer_seed_escalates_in_worktree_flow(project, tmp_path):
    _install_short_renderer_case(project, tmp_path, renderer_stub=True)
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    attach_profile(adapter)

    summary = engine.run()

    assert summary.paused and adapter.sessions == []
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert BMAD_SCRIPTS_SEED_REL in (engine.state.paused_reason or "")
    assert Path(task.worktree_path).is_dir()
    assert "worktree-opened" in journal_kinds(engine)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_short_renderer_seed_does_not_escalate_an_inline_skill(project, tmp_path):
    """The exact consumer-side era conjunct: a pre-#2601 inline SKILL.md never
    reads the renderer surface, even when the provisioning predicate emits a sentinel."""
    _install_short_renderer_case(project, tmp_path, renderer_stub=False)
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    attach_profile(adapter)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert "story-escalated" not in journal_kinds(engine)
    skipped = [
        entry for entry in engine.journal.entries() if entry["kind"] == "worktree-seed-skipped"
    ]
    assert skipped and BMAD_SCRIPTS_SEED_REL in skipped[0]["entries"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_undelivered_arbitrary_seed_is_journaled_never_escalated(project, tmp_path):
    ignore_before_commit(project, ".mcp.json")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    shared = tmp_path / "shared-mcp.json"
    shared.write_text("{}\n", encoding="utf-8")
    (project.project / ".mcp.json").symlink_to(shared)
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(worktree_seed=(".mcp.json",)),
    )

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    dropped = [
        entry for entry in engine.journal.entries() if entry["kind"] == "worktree-seed-dropped"
    ]
    assert len(dropped) == 1 and dropped[0]["entries"] == [".mcp.json"]
    assert "story-escalated" not in journal_kinds(engine)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_out_of_project_leaf_linked_ledger_drop_is_journaled(project, tmp_path):
    """DW-432: an untracked ledger that is a leaf symlink to a file outside the
    project stays unseeded (the out-of-project exclusion), but the drop is named in
    `worktree-seed-dropped` instead of passing silently — and the outside target is
    left unchanged.

    Ablation: drop the `_artifact_seed_drops` merge in `run_isolated` and no
    `worktree-seed-dropped` entry is journaled."""
    ignore_before_commit(project, "deferred-work.md")
    outside = tmp_path / "outside-ledger.md"
    outside.write_text("# Deferred Work\n", encoding="utf-8")
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.symlink_to(outside)
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert git(project.project, "check-ignore", rel).strip() == rel
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    seen: list[bool] = []
    inner = wt_dev_effect(project, "1-1-a", followup_review=False)

    def effect(spec):
        wt_ledger = project.rebased(spec.cwd).deferred_work
        seen.append(wt_ledger.is_file() or wt_ledger.is_symlink())
        return inner(spec)

    engine, _ = make_engine(project, [effect])
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert seen == [False]  # still not seeded: naming only
    dropped = [
        entry for entry in engine.journal.entries() if entry["kind"] == "worktree-seed-dropped"
    ]
    assert len(dropped) == 1 and rel in dropped[0]["entries"]
    assert outside.read_text(encoding="utf-8") == "# Deferred Work\n"


def test_undelivered_module_skill_is_journaled_never_escalated(project):
    """#464 — a wheel-bundled MODULE_SKILL whose content never reached the unit
    worktree is journaled under its own kind, and the run still completes.

    The obstruction is the real copier's, not a mock's: a plain FILE tracked at the
    skill's destination rel is carried into the checkout by `git worktree add`, and
    `_copy_traversable`'s no-clobber then prunes the whole subtree at its root (a
    non-directory squatting a directory target wins, and mkdir must never replace
    it). So the copy loop lands nothing and the real predicate reports it under the
    real engine.

    `attach_profile` is REQUIRED, not decoration: MockAdapter deliberately carries
    no profile, `worktree_profiles` then yields no skill trees at all, and the
    MODULE_SKILLS copy loop and this predicate never run — the test would pass
    while asserting nothing.

    Ablation: delete the `module_skills_seed_undelivered` call (or its journal
    append) in `WorktreeFlow.run_isolated` and the entry assertion fails; route its
    result into `escalate_unit` instead and the `summary.done == 1` assertion
    fails. Both halves of "journaled, never escalated" are load-bearing."""
    tree = ".claude/skills"
    squatted = "bmad-loop-sweep"
    assert squatted in MODULE_SKILLS  # the precondition that makes this bite
    squatter = project.project / tree / squatted
    squatter.parent.mkdir(parents=True, exist_ok=True)
    squatter.write_text("a file where the wheel has a directory\n", encoding="utf-8")
    # NOT gitignored and committed by `git add -A`: only a TRACKED squatter rides
    # the checkout into the worktree, where the copier meets it.
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    attach_profile(adapter)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    dropped = [
        entry
        for entry in engine.journal.entries()
        if entry["kind"] == "worktree-module-skills-dropped"
    ]
    assert len(dropped) == 1 and dropped[0]["entries"] == [f"{tree}/{squatted}"]
    assert "story-escalated" not in journal_kinds(engine)
    # Provenance stays observable: the wheel's own skills report under their own
    # kind, never folded into the arbitrary-seed one.
    assert "worktree-seed-dropped" not in journal_kinds(engine)


def test_hook_config_is_seeded_for_every_non_hookless_profile(project, monkeypatch):
    """#471 — the seed list and the shield list were built from two unreconciled
    sources, and `hooks.config_path` was only ever in the SHIELD one. Whether a
    profile's hook config got seeded therefore depended on that profile happening to
    name the path twice: claude's `seed_files` carries `.claude/settings.json`, which
    is also its `config_path`, so claude worked by coincidence; codex's carries
    `.codex/config.toml` and NOT `.codex/hooks.json`, so a codex stage ran without the
    project's own hook config.

    ⚠️ THE FIXTURE MUST BE CODEX, and this test ablated GREEN when it was written with
    claude — claude's `config_path` is already one of its `seed_files`, so the new
    derivation is a no-op there and the test could not tell the fix from the bug. The
    coincidence #471 reports is the same thing that makes claude useless as a fixture.

    Pinned on the resolved `config_path` rather than on a literal path, because the
    point of deriving it is that a future profile cannot regress the same way.

    Ablation: drop the `seeds.append(profile.hooks.config_path)` arm and the gitignored
    hook config is absent from the worktree's seed set."""
    from bmad_loop.adapters.profile import get_profile

    codex = get_profile("codex")
    hook_rel = codex.hooks.config_path
    assert not codex.hookless and hook_rel
    assert hook_rel not in codex.seed_files  # the precondition that makes this bite
    ignore_before_commit(project, hook_rel)
    (project.project / hook_rel).parent.mkdir(parents=True, exist_ok=True)
    (project.project / hook_rel).write_text('{"marker": "from-the-main-repo"}\n', encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    seen: list[list[str]] = []
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    # `worktree_profiles` reads `adapter.profile` and the mock has none, so the seed
    # list would be empty for reasons unrelated to this behavior. Give it the real
    # codex profile: the derivation under test is per-profile, so a profile is the
    # fixture, not a mock of one.
    monkeypatch.setattr(adapter, "profile", codex, raising=False)
    # A codex stage now meets the DW-341 worktree trust gate; never spawn a real
    # `codex` here — this test is about seeding, so the worktree reads as trusted.
    monkeypatch.setattr(
        worktree_flow.codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: worktree_flow.codex_trust.TrustResult("trusted", "stub"),
    )
    real = worktree_flow.provision_worktree

    def spy(worktree, profiles, repo_root, **kwargs):
        seen.append(list(kwargs.get("seed_files") or ()))
        return real(worktree, profiles, repo_root, **kwargs)

    monkeypatch.setattr(worktree_flow, "provision_worktree", spy)
    summary = engine.run()

    assert summary.done == 1
    assert seen and all(hook_rel in seed_list for seed_list in seen)


@pytest.mark.parametrize("status", ["untrusted", "unverifiable"])
def test_codex_worktree_without_hook_trust_escalates_before_any_session(
    project, monkeypatch, status
):
    """DW-341: Codex silently skips hooks it has not trusted, so the session's Stop
    would never reach the orchestrator. The unit escalates pre-dispatch — no coding
    session starts — and the worktree stays mounted at its deterministic path so the
    operator can grant trust and resume. A unit worktree is a linked worktree of the
    project repo, so the remediation names the main checkout, whose hooks and hook
    trust Codex applies to it.

    Ablation: delete BOTH gate calls (``gate_codex_hook_trust`` in ``run_isolated`` and
    in ``Engine._run_session``) and the mock adapter runs both sessions to DONE instead
    of pausing. Each call alone is pinned by its own test below."""
    from bmad_loop.adapters.profile import get_profile

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    monkeypatch.setattr(adapter, "profile", get_profile("codex"), raising=False)
    queried: list[Path] = []

    def trust(path, _profile, *, binary=None, marker=None):
        queried.append(path)
        return worktree_flow.codex_trust.TrustResult(status, "hook trust is stale for Stop")

    monkeypatch.setattr(worktree_flow.codex_trust, "project_hook_trust", trust)

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.paused and adapter.sessions == []
    assert task.phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert "Codex hook trust" in reason and status in reason
    assert task.worktree_path and task.worktree_path in reason
    assert "hook trust is stale for Stop" in reason
    assert (
        f"Open Codex in the main checkout {project.project.resolve()}, accept its hook trust prompt"
        in reason
    )
    # The recovery command comes only from escalate_unit's own suffix: once.
    assert "bmad-loop resume" not in reason and "resolve" not in reason
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert attention.count("`bmad-loop resume test-run`") == 1
    assert queried == [Path(task.worktree_path)]
    assert Path(task.worktree_path).is_dir()  # kept for the operator to trust
    kinds = journal_kinds(engine)
    assert kinds.index("worktree-opened") < kinds.index("story-escalated")


def test_codex_worktree_with_hook_trust_queries_worktree_and_launch_binary(project, monkeypatch):
    """The trusted leg: aimed at the worktree and the binary the adapter launches, with
    a stage's ``extra_args`` folded into the queried profile as ``bypass_args``. One
    unit-entry query (dev and review share the mock here, so it is deduped), then one
    per session from ``Engine._run_session`` (dev, then review)."""
    from bmad_loop.adapters.profile import get_profile

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    monkeypatch.setattr(adapter, "profile", get_profile("codex"), raising=False)
    monkeypatch.setattr(adapter, "binary", "/opt/codex/bin/codex", raising=False)
    monkeypatch.setattr(adapter, "extra_args", ("--custom",), raising=False)
    queried: list[tuple[Path, str | None, tuple[str, ...]]] = []

    def trust(path, profile, *, binary=None, marker=None):
        queried.append((path, binary, profile.bypass_args))
        return worktree_flow.codex_trust.TrustResult("trusted", "stub")

    monkeypatch.setattr(worktree_flow.codex_trust, "project_hook_trust", trust)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "")
    assert wt.parent.name == "worktrees" and wt.name == "1-1-a"
    assert queried == [(wt, "/opt/codex/bin/codex", ("--custom",))] * 3


def test_codex_reviewer_untrusted_escalates_at_unit_entry_before_the_dev_session(
    project, monkeypatch
):
    """Dev on a non-Codex CLI, review on Codex: the unit-entry gate checks every
    dev/review role, so an untrusted Codex reviewer escalates the unit before the dev
    session spends any work — not after it, at the review session's launch.

    Ablation: delete the ``gate_codex_hook_trust(task, unit.path)`` call in
    ``run_isolated`` and the dev session runs; only the per-session gate then stops
    the review launch."""
    from bmad_loop.adapters.profile import get_profile

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    reviewer = MockAdapter([wt_review_effect(project, "1-1-a", clean=True)])
    monkeypatch.setattr(reviewer, "profile", get_profile("codex"), raising=False)
    engine, dev = make_engine(project, [wt_dev_effect(project, "1-1-a")], review_adapter=reviewer)
    monkeypatch.setattr(
        worktree_flow.codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: worktree_flow.codex_trust.TrustResult("untrusted", "stub"),
    )

    summary = engine.run()

    assert summary.paused and dev.sessions == [] and reviewer.sessions == []
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    assert "for the review session's worktree" in (engine.state.paused_reason or "")


@pytest.mark.parametrize("resume_isolation", ["worktree", "none"])
def test_resume_arm_into_an_untrusted_codex_review_session_escalates_without_launch(
    project, monkeypatch, resume_isolation
):
    """A resume arm reopens a mounted unit and drives sessions WITHOUT passing through
    ``run_isolated``'s unit-entry gate: here the host died in the dev session's
    post-session window, so resume replays the recorded dev result (``resume-verify``)
    and continues into a review session. Trust for the worktree is gone by then (e.g. the
    Codex config was reset), so the per-session gate escalates before the review
    session starts, and the worktree stays mounted for the operator.

    The ``none`` row resumes under a live ``isolation = "none"`` edit:
    ``_finish_inflight`` still reopens the recorded mount, so the gate must key on
    the session's path, never on live policy.

    Ablation: delete the ``gate_codex_hook_trust`` call in ``Engine._run_session`` and
    the review session launches and the unit reaches DONE; gate it on
    ``self._worktree_flow.isolated`` as well and the ``none`` row launches."""
    from bmad_loop.adapters.profile import get_profile

    codex = get_profile("codex")
    verdict = {"status": "trusted"}
    queried: list[Path] = []

    def trust(path, _profile, *, binary=None, marker=None):
        queried.append(path)
        return worktree_flow.codex_trust.TrustResult(verdict["status"], "stub reason")

    monkeypatch.setattr(worktree_flow.codex_trust, "project_hook_trust", trust)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(project, [wt_dev_effect(project, "1-1-a")])
    monkeypatch.setattr(adapter, "profile", codex, raising=False)
    original_emit = engine._emit

    def crashing_emit(stage, *args, **kwargs):
        if stage == "post_session":
            raise RuntimeError("host died in the post-session window")
        return original_emit(stage, *args, **kwargs)

    engine._emit = crashing_emit
    assert engine.run().crashed
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DEV_RUNNING and crashed.worktree_path
    wt = Path(crashed.worktree_path)
    assert wt.is_dir()

    verdict["status"] = "untrusted"
    queried.clear()
    resumed, resumed_adapter = resume_engine(
        project,
        engine,
        [wt_review_effect(project, "1-1-a", clean=True)],
        policy=_in_place_policy() if resume_isolation == "none" else None,
    )
    assert resumed._worktree_flow.isolated is (resume_isolation == "worktree")
    monkeypatch.setattr(resumed_adapter, "profile", codex, raising=False)
    summary = resumed.run()

    assert summary.paused and resumed_adapter.sessions == []
    task = resumed.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    kinds = journal_kinds(resumed)
    assert "resume-verify" in kinds and "resume-restart" not in kinds
    # The gate sits before the session-start journal: a refused launch leaves none.
    assert "session-start" not in kinds[kinds.index("resume-verify") :]
    reason = resumed.state.paused_reason or ""
    assert f"Codex hook trust is untrusted for the review session's worktree {wt}" in reason
    assert queried == [wt]
    assert wt.is_dir()  # kept for the operator to trust, re-arm, and resume


def test_codex_gate_reads_the_provisioned_worktree_hook_config(project, monkeypatch):
    """Gate-after-provisioning, with the REAL trust oracle: only the Codex app-server
    query (``_hooks_list``) and the binary lookup are stubbed, so
    ``project_hook_trust`` reads the worktree's own ``.codex/hooks.json`` and joins
    its relay commands to the (stubbed) Codex answer. The stub answers from the config
    it finds at the queried cwd — so a gate that ran before provisioning wrote that
    config would read nothing and escalate. Zero tokens; no real ``codex`` spawns."""
    import json

    from bmad_loop.adapters.profile import get_profile

    codex = get_profile("codex")
    trust_mod = worktree_flow.codex_trust
    listed: list[Path] = []

    def hooks_list(_binary, cwd, _env):
        config_path = (cwd / codex.hooks.config_path).resolve()
        config = json.loads(config_path.read_text(encoding="utf-8"))
        hooks = [
            {
                "sourcePath": str(config_path),
                "eventName": trust_mod._EVENTS[canonical],
                "handlerType": "command",
                "command": hook["command"],
                "trustStatus": "trusted",
                "enabled": True,
            }
            for canonical, groups in config["hooks"].items()
            if canonical in trust_mod._EVENTS
            for group in groups
            for hook in group["hooks"]
        ]
        listed.append(cwd)
        return {"data": [{"cwd": str(cwd.resolve()), "hooks": hooks, "errors": [], "warnings": []}]}

    monkeypatch.setattr(trust_mod, "_hooks_list", hooks_list)
    monkeypatch.setattr(trust_mod, "resolved_codex_binary", lambda *_a, **_k: "/fake/codex")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    monkeypatch.setattr(adapter, "profile", codex, raising=False)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, engine.state.paused_reason
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "")
    assert listed and all(cwd == wt for cwd in listed)


def test_codex_gate_trusts_the_main_checkout_hooks_codex_reports_for_a_linked_worktree(
    project, monkeypatch
):
    """The real gate in a real provisioned unit worktree, answered as Codex (>= 0.131)
    answers for a linked worktree: ``hooks/list`` reports the MAIN checkout's
    ``.codex/hooks.json`` (trusted, enabled, the installed relay commands) and never
    the worktree's own copy. One grant in the main checkout covers the unit, so
    there is no trust escalation and the sessions launch. Only ``_hooks_list`` and
    the binary lookup are stubbed; zero tokens, no real ``codex``.

    Ablation: map nothing in ``codex_trust._hook_source_paths`` (the pre-fix
    behavior: only the worktree's own path is accepted) and the unit escalates
    with "omitted the SessionStart relay"."""
    import json

    from bmad_loop.adapters.profile import get_profile
    from bmad_loop.install import _hook_command, merge_hooks

    codex = get_profile("codex")
    trust_mod = worktree_flow.codex_trust
    main_config = project.project / codex.hooks.config_path
    commands = {event: _hook_command(project.project, codex, event) for event in trust_mod._EVENTS}
    data, _ = merge_hooks({}, commands, codex.hooks.dialect)
    ignore_before_commit(project, codex.hooks.config_path)
    main_config.parent.mkdir(parents=True, exist_ok=True)
    main_config.write_text(json.dumps(data), encoding="utf-8")
    listed: list[Path] = []

    def hooks_list(_binary, cwd, _env):
        # Codex reads the main checkout's live file, never the worktree's copy.
        config = json.loads(main_config.read_text(encoding="utf-8"))
        hooks = [
            {
                "sourcePath": str(main_config.resolve()),
                "eventName": trust_mod._EVENTS[canonical],
                "handlerType": "command",
                "command": hook["command"],
                "trustStatus": "trusted",
                "enabled": True,
            }
            for canonical, groups in config["hooks"].items()
            if canonical in trust_mod._EVENTS
            for group in groups
            for hook in group["hooks"]
        ]
        # MEASURED at query time (merge-back removes the worktree): a provisioned
        # linked worktree of the project repo, which Codex maps to the main checkout.
        listed.append(cwd)
        layouts.append(
            ((cwd / ".git").is_file(), (cwd / ".codex").is_dir(), trust_mod.worktree_hook_root(cwd))
        )
        return {"data": [{"cwd": str(cwd.resolve()), "hooks": hooks, "errors": [], "warnings": []}]}

    layouts: list[tuple[bool, bool, Path | None]] = []
    monkeypatch.setattr(trust_mod, "_hooks_list", hooks_list)
    monkeypatch.setattr(trust_mod, "resolved_codex_binary", lambda *_a, **_k: "/fake/codex")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    monkeypatch.setattr(adapter, "profile", codex, raising=False)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, engine.state.paused_reason
    assert len(adapter.sessions) == 2
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "")
    assert listed and all(cwd == wt for cwd in listed)
    assert layouts and all(
        layout == (True, True, project.project.resolve()) for layout in layouts
    ), layouts
    assert "story-escalated" not in journal_kinds(engine)


def test_main_checkout_codex_session_in_an_isolated_run_never_queries_trust(project, monkeypatch):
    """A session in the main checkout during an isolated run (a sweep/triage or
    migration-triage session: ``workspace.root == repo_root``) is outside the gate —
    the main checkout's trust is the operator's own, and ``validate`` covers it.

    Ablation: replace the ``workspace.root != repo_root`` condition in
    ``Engine._run_session`` with ``True`` and the stubbed oracle fails the test."""
    from bmad_loop.adapters.profile import get_profile

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(project, [SessionResult(status="completed")])
    engine.adapters["triage"] = adapter  # SweepEngine registers this; wire it here
    monkeypatch.setattr(adapter, "profile", get_profile("codex"), raising=False)
    monkeypatch.setattr(
        worktree_flow.codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: pytest.fail("main-checkout session must not query Codex trust"),
    )
    assert engine._worktree_flow.isolated  # MEASURED: the run is isolated
    assert engine.workspace.root == engine.paths.repo_root
    task = StoryTask(story_key="1-1-a", epic=1)
    engine.state.tasks[task.story_key] = task
    engine._save()

    result = engine._run_session(task, role="triage", prompt="p", seq=1)

    assert result.status == "completed" and len(adapter.sessions) == 1
    assert task.phase != Phase.ESCALATED


def test_non_codex_worktree_never_queries_codex_trust(project, monkeypatch):
    """Claude (and profile-less fakes) are outside the gate entirely."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    attach_profile(adapter)
    monkeypatch.setattr(
        worktree_flow.codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: pytest.fail("non-Codex worktree must not query Codex trust"),
    )

    summary = engine.run()

    assert summary.done == 1 and not summary.paused


@pytest.mark.parametrize("merge_strategy", ["merge", "ff"])
def test_worktree_parked_unit_merges_like_a_done_one(project, merge_strategy):
    """`integrate_unit` branches on DONE-vs-everything-else, and a park is the one
    non-DONE terminal that CARRIES A COMMIT. Left on the else arm the unit is torn
    down as failed and finished work is stranded on a deleted branch — over an
    obligation that lives outside the repo entirely.

    The `ff` leg is the #356 acceptance regression guard: the committed park
    record must never cost a fast-forward merge-back — the failure every
    commit-something-on-the-target sketch died on, and the reason the record is
    written inside the unit's own commit window instead.

    Ablation: narrow the merge test back to `== Phase.DONE` and this fails with
    the story's change absent from the target branch. For the record's placement,
    root `_write_park_record` at `self.paths.project` instead of the workspace
    and both legs fail on the ls-tree assertion — the record sits untracked at
    the target instead of riding the merge."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    actions = ["publish the _acme-challenge TXT record"]
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project, "1-1-a", final_status="awaiting-operator", operator_actions=actions
            )
        ],
        policy=wt_policy(merge_strategy=merge_strategy),
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.AWAITING_OPERATOR and summary.awaiting_operator == 1
    # the merge happened: the unit's work is on the target branch, not stranded
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert worktree_clean(project.project)
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds and "story-awaiting-operator" in kinds
    assert "unit-closed" not in kinds  # the failed-unit teardown arm never ran
    # the park record rode the unit's own commit through the merge (#356): it is
    # tracked at the target root — written into the WORKTREE, not the main root,
    # where it would have sat untracked beside the merge instead of inside it —
    # and `confirm` can resolve the story from the project alone
    assert ".bmad-loop/operator/1-1-a.json" in git(
        project.project, "ls-tree", "-r", "--name-only", "HEAD"
    )
    from bmad_loop import operatoractions

    (story,) = operatoractions.resolve(project.project, project)
    assert story.confirmable, story.drift()
    assert story.commit  # derived from the record's history on the target branch


def test_a_parked_story_confirms_on_a_fresh_clone(project, tmp_path):
    """The #356 acceptance criterion end to end: a story parks under worktree
    isolation, its record rides the unit's commit through the merge-back, and a
    clone that never ran the orchestrator — no run state, no journal, nothing
    machine-local — lists and confirms it from the committed files alone.

    Ablation: delete the `_write_park_record` call in `_finalize_commit_phase`
    and this fails at the confirm — the clone sees a parked board it cannot
    resolve a spec for."""
    from conftest import install_bmad_config

    from bmad_loop import bmadconfig, cli, operatoractions, sprintstatus

    install_bmad_config(project)  # `confirm` resolves the clone's paths from it
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    actions = ["publish the _acme-challenge TXT record"]
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project, "1-1-a", final_status="awaiting-operator", operator_actions=actions
            )
        ],
    )
    summary = engine.run()
    assert summary.awaiting_operator == 1

    clone = tmp_path / "fresh-clone"
    git(tmp_path, "clone", "-q", str(project.project), str(clone))
    # a clone carries no local identity; the confirm commit needs one
    git(clone, "config", "user.email", "operator@test")
    git(clone, "config", "user.name", "operator")

    assert cli.main(["confirm", "--project", str(clone), "1-1-a", "--yes"]) == 0
    clone_paths = bmadconfig.load_paths(clone)
    assert sprintstatus.story_status(clone_paths.sprint_status, "1-1-a") == "done"
    assert "confirm 1-1-a" in git(clone, "log", "-1", "--format=%s")
    assert operatoractions.load(clone) == {}  # the record's deletion rode the commit
    assert worktree_clean(clone)


def test_worktree_run_dir_is_outside_worktree(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    opened = []
    orig = Journal.append

    def spy(self, kind, **kw):
        if kind == "worktree-opened":
            opened.append(kw["path"])
        return orig(self, kind, **kw)

    Journal.append = spy
    try:
        engine.run()
    finally:
        Journal.append = orig

    assert opened, "expected a worktree-opened event"
    wt = opened[0]
    # run state lives in the main repo, never inside the worktree
    assert str(engine.run_dir.resolve()).startswith(str(project.project.resolve()))
    assert not str(engine.run_dir.resolve()).startswith(str(wt))


def test_worktree_multiple_stories_serialize_onto_target(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a"),
            wt_review_effect(project, "1-1-a", clean=True),
            wt_dev_effect(project, "1-2-b"),
            wt_review_effect(project, "1-2-b", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.done == 2
    src = (project.project / "src.txt").read_text()
    assert "change for 1-1-a" in src and "change for 1-2-b" in src
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert worktree_clean(project.project)


# ----------------------------------------------------------------- branch naming


def test_branch_per_story_naming(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(branch_per="story", delete_branch=False),
    )
    engine.run()
    assert engine.state.tasks["1-1-a"].branch == "bmad-loop/test-run/1-1-a"
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def test_branch_per_run_naming(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(branch_per="run", delete_branch=False),
    )
    engine.run()
    assert engine.state.tasks["1-1-a"].branch == "bmad-loop/test-run"
    assert branch_exists(project.project, "bmad-loop/test-run")


def test_unit_branch_embeds_epic_slug(project, monkeypatch):
    """A work source that names the unit's epic (tickets mode: the epic slug,
    through `Engine._unit_branch_epic`) gets `bmad-loop/<run>/<epic>/<unit>`, each
    segment ref-sanitized on its own, and real git accepts it; the seam reaches
    the mount through `WorktreeFlow`. Ablation (performed): drop the
    `epic_segment` pass-through in `WorktreeFlow` and the run's branch has no
    epic segment — this FAILS."""
    from bmad_loop.workspace import open_unit_workspace, unit_branch_name

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    unit = open_unit_workspace(
        project.project,
        project,
        "test-run",
        "1.1",
        "main",
        "story",
        run_dir,
        epic_segment="epic cart",
    )
    assert unit.branch == unit_branch_name("test-run", "1.1", "story", epic_segment="epic cart")
    assert unit.branch.startswith("bmad-loop/test-run/epic_cart-") and unit.branch.endswith("/1.1")
    assert branch_exists(project.project, unit.branch)  # real git accepted the name

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(branch_per="story", delete_branch=False),
    )
    monkeypatch.setattr(engine, "_unit_branch_epic", lambda task: "epic-cart")
    engine.run()
    assert engine.state.tasks["1-1-a"].branch == "bmad-loop/test-run/epic-cart/1-1-a"
    assert branch_exists(project.project, "bmad-loop/test-run/epic-cart/1-1-a")


def test_unit_branch_unchanged_without_epic():
    """No epic segment — every mode but tickets — keeps today's names byte for
    byte, and `branch_per = "run"` ignores the segment: one branch per run."""
    from bmad_loop.workspace import unit_branch_name

    for epic in (None, ""):
        assert unit_branch_name("r1", "1-1-a", "story", epic_segment=epic) == "bmad-loop/r1/1-1-a"
    assert unit_branch_name("r1", "1-1-a", "story") == "bmad-loop/r1/1-1-a"
    assert unit_branch_name("r1", "1.1", "run", epic_segment="epic-cart") == "bmad-loop/r1"
    assert Engine._unit_branch_epic(object.__new__(Engine), StoryTask("1-1-a", 1)) is None


def test_dirty_unit_key_branch_is_created_by_real_git(project):
    """#102: a unit key carrying ref-illegal sequences reached `git branch` raw and
    blew up at worktree-mount time. `unit_branch_name` now ref-sanitizes both
    segments, so real git accepts the name — while the worktree dir (safe_segment)
    and the branch (safe_ref_segment) are each sanitized on their own alphabet."""
    from bmad_loop.workspace import open_unit_workspace, unit_branch_name

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    key = "story/1:2..3@{now}.lock"
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    unit = open_unit_workspace(project.project, project, "test-run", key, "main", "story", run_dir)

    assert unit.branch == unit_branch_name("test-run", key, "story")
    assert unit.branch.startswith("bmad-loop/test-run/story_1_2__3_{now}.lock-")
    assert branch_exists(project.project, unit.branch)  # real git accepted the name
    assert unit.path.is_dir() and unit.path.name != key  # dir sanitized separately


# ----------------------------------------------------------------- merge strategies


def test_worktree_squash_merge_linear_history(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="squash"),
    )
    summary = engine.run()
    assert summary.done == 1
    assert git(project.project, "log", "--oneline", "--merges") == ""  # squash → linear


# ----------------------------------------------------------------- failure preservation


def _defer_script(project, key):
    """Dev succeeds, then review never converges → plateau defer. Consumers must
    pin ``limits=LimitsPolicy(max_followup_reviews=99)`` so the default damping cap
    (1) doesn't force-converge the second review pass — this script tests the
    exhaustion/defer plateau, not damping."""
    return [wt_dev_effect(project, key)] + [
        wt_review_effect(project, key, clean=False, patched=1) for _ in range(3)
    ]


# damping pinned high so _defer_script's 3 non-clean rounds reach the exhaustion
# plateau instead of force-converging at the cap
_NO_DAMP = LimitsPolicy(max_followup_reviews=99)


def test_worktree_defer_keeps_failed_unit(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project, _defer_script(project, "1-1-a"), policy=wt_policy(limits=_NO_DAMP)
    )
    summary = engine.run()

    assert summary.deferred == 1 and summary.done == 0 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    # the failed unit's diff is preserved for forensics
    patch = engine.run_dir / "failed" / "1-1-a" / "changes.patch"
    assert patch.is_file()
    assert "change for 1-1-a" in patch.read_text()
    # keep_failed default → worktree + branch remain mounted for inspection
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    listed = [p.resolve() for p in worktree_list(project.project)]
    assert project.project.resolve() in listed and len(listed) == 2
    # the main repo is untouched by the failed unit
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    assert worktree_clean(project.project)
    # #333: this script never rolls back (dev succeeds; the reviews plateau), so
    # nothing was parked and the notice points at the kept branch alone. Pin that
    # premise — a bare `is None` would also pass if isolation simply never parked,
    # which is false: see test_isolated_defer_names_the_earlier_rolled_back_attempt.
    assert "rollback-auto" not in journal_kinds(engine)
    assert task.preserve_ref is None
    attention = (engine.run_dir / "ATTENTION").read_text()
    assert "story deferred: 1-1-a" in attention
    assert "failed work kept on branch `bmad-loop/test-run/1-1-a`" in attention


def test_worktree_defer_without_keep_drops_worktree_but_saves_patch(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        _defer_script(project, "1-1-a"),
        policy=wt_policy(keep_failed=False, limits=_NO_DAMP),
    )
    summary = engine.run()

    assert summary.deferred == 1
    patch = engine.run_dir / "failed" / "1-1-a" / "changes.patch"
    assert patch.is_file() and "change for 1-1-a" in patch.read_text()
    # not kept → worktree removed, branch deleted
    assert not branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    # #333: the branch is gone, so the notification must not name it — the patch
    # in the run dir is the only surviving artifact.
    attention = (engine.run_dir / "ATTENTION").read_text()
    assert "story deferred: 1-1-a" in attention and "kept on branch" not in attention


def _track_hook_config(project) -> None:
    """Commit a TRACKED `.claude/settings.json` that provisioning will rewrite and
    pin skip-worktree (DW-368) — the shape whose story edits `git diff` cannot see."""
    settings = project.project / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls)"]}}, indent=2) + "\n", encoding="utf-8"
    )
    git(project.project, "add", "-f", ".claude/settings.json")


def _editing_hook_config(effect):
    """``effect``, preceded by a story edit to the pinned hook config."""

    def dev(spec):
        cfg_path = spec.cwd / ".claude" / "settings.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["storyAddedKey"] = "dw-479"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        return effect(spec)

    return dev


def _assert_patch_carries_the_pinned_edit(patch: Path) -> None:
    text = patch.read_text(encoding="utf-8")
    git_part, _, pinned_part = text.partition("# bmad-loop (DW-479)")
    assert "change for 1-1-a" in git_part
    # the premise: the pin is real, so `git diff` alone never saw the edit
    assert "storyAddedKey" not in git_part
    assert "# .claude/settings.json: changed outside the relay hooks" in pinned_part
    assert '# +  "storyAddedKey": "dw-479"' in pinned_part


def _run_pinned_edit_defer(project, keep_failed: bool):
    _track_hook_config(project)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    assert verify.path_tracked(project.project, ".claude/settings.json")
    script = _defer_script(project, "1-1-a")
    script[0] = _editing_hook_config(script[0])
    engine, adapter = make_engine(
        project, script, policy=wt_policy(keep_failed=keep_failed, limits=_NO_DAMP)
    )
    attach_profile(adapter)
    summary = engine.run()
    assert summary.deferred == 1
    return engine


@pytest.mark.parametrize("keep_failed", [False, True], ids=["dropped", "kept"])
def test_worktree_defer_patch_carries_a_pinned_hook_config_edit(project, keep_failed):
    """DW-479: provisioning pins a TRACKED hook config skip-worktree after rewriting
    its relay hooks, so `git diff <baseline>` reads the story's own edit to it as
    clean. With keep_failed=false the worktree is torn down, and the forensic patch
    is the only copy left — it must carry the edit; a kept unit's patch carries it too.

    Ablation: drop `forensic_extra=` from the DEFERRED arm's `close_unit_workspace`
    call and the patch lacks the key."""
    engine = _run_pinned_edit_defer(project, keep_failed)

    patch = engine.run_dir / "failed" / "1-1-a" / "changes.patch"
    _assert_patch_carries_the_pinned_edit(patch)
    # the commented section must not break an all-or-nothing `git apply` of the rest
    git(project.project, "apply", "--check", str(patch))
    # kept or dropped, the patch is the same record; only the mount's fate differs
    assert (len(worktree_list(project.project)) == 2) is keep_failed


@pytest.mark.parametrize("keep_failed", [False, True], ids=["dropped", "kept"])
def test_worktree_defer_drops_the_pinned_config_record_only_with_the_mount(project, keep_failed):
    """DW-502: the pinned-config record holds a copy of the operator's settings
    text. A DEFERRED teardown that removed the worktree drops it, as the DONE path
    does; a kept worktree keeps it (the record backs `gc_run_worktrees`' refusal).
    Asserted on state.json, which is where the copy would linger.

    Ablation: drop the `_drop_pinned_config_record` call from the DEFERRED arm and
    the dropped row keeps the record; gate it on nothing (clear unconditionally) and
    the kept row loses it."""
    engine = _run_pinned_edit_defer(project, keep_failed)

    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    assert Path(task.worktree_path).is_dir() is keep_failed
    if keep_failed:
        assert set(task.pinned_config_rewrites) == {".claude/settings.json"}
    else:
        assert task.pinned_config_rewrites == {}


_HARVEST_CARRY = {
    "summary": "Retry loop has no ceiling",
    "evidence": "the backoff doubles forever with no cap",
    "location": "src/retry.py:88",
    "severity": "medium",
}

_HARVEST_CARRY_LATER = {
    "summary": "Timeout path drops the cancellation reason",
    "evidence": "the timeout handler replaces the original exception",
    "location": "src/timeout.py:41",
    "severity": "high",
}


def _harvest_record(finding=None):
    finding = finding or _HARVEST_CARRY
    return {
        "origin": "spec-deferred abc123",
        "title": finding["summary"],
        "reason": finding["evidence"],
        "location": finding["location"],
        "severity": finding["severity"],
        "source_spec": "spec-1-1-a.md",
    }


def _main_harvest_entries(project):
    from bmad_loop import deferredwork

    text = project.deferred_work.read_text(encoding="utf-8")
    return deferredwork.parse_ledger(text)


def _harvest_carry_events(engine):
    return [entry for entry in engine.journal.entries() if entry["kind"] == "harvest-carried"]


def _rows(engine, kind: str) -> list[dict]:
    """Every journal row of one kind. The negative form (`== []`) is half of what the
    DW-237 refusal rows below assert: the refusal REPLACES the publish, so both the
    commit row and the `-uncommitted` degrade row must be absent, not merely joined."""
    return [entry for entry in engine.journal.entries() if entry["kind"] == kind]


def test_deferred_isolated_unit_carries_harvest_before_terminal_save(project):
    """A dropped failed worktree cannot be the only durable home of its finding."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    script = [wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY])] + [
        wt_review_effect(project, "1-1-a", clean=False, patched=1) for _ in range(3)
    ]
    engine, _ = make_engine(
        project,
        script,
        policy=wt_policy(keep_failed=False, limits=_NO_DAMP),
    )
    terminal_saves: list[bool] = []
    real_save = engine._save

    def observe_terminal_save() -> None:
        task = engine.state.tasks.get("1-1-a")
        if task is not None and task.phase == Phase.DEFERRED:
            terminal_saves.append(project.deferred_work.is_file())
        real_save()

    engine._save = observe_terminal_save
    summary = engine.run()

    assert summary.deferred == 1 and not summary.paused and not summary.crashed
    assert terminal_saves and terminal_saves[0] is True
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [path.resolve() for path in worktree_list(project.project)] == [
        project.project.resolve()
    ]
    assert not branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def test_deferred_carry_commit_failure_resumes_before_terminal_integration(project, monkeypatch):
    """A carry fault cannot strand a terminal task before defer teardown."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    script = [wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY])] + [
        wt_review_effect(project, "1-1-a", clean=False, patched=1) for _ in range(3)
    ]
    engine, _ = make_engine(
        project,
        script,
        policy=wt_policy(keep_failed=False, limits=_NO_DAMP),
    )
    real_commit = verify.commit_paths
    failures = 0

    def commit_fails_once(*args, **kwargs):
        nonlocal failures
        if kwargs.get("run_hooks") is False:
            # The engine's pre-review ledger bookkeeping commit (#772) is not the
            # carry under test; let it through so the fault lands on the carry.
            return real_commit(*args, **kwargs)
        failures += 1
        if failures == 1:
            raise verify.GitError("commit hook rejects deferred carry")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(verify, "commit_paths", commit_fails_once)

    assert engine.run().crashed

    failed = load_state(engine.run_dir).tasks["1-1-a"]
    assert failed.phase == Phase.REVIEW_VERIFY
    assert failed.harvest_carry_commit_pending is True
    assert Path(failed.worktree_path).is_dir()
    assert "story-deferred" not in journal_kinds(engine)
    assert "unit-closed" not in journal_kinds(engine)

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    restored = load_state(resumed.run_dir).tasks["1-1-a"]
    assert summary.deferred == 1 and not summary.crashed and not summary.paused
    assert restored.phase == Phase.DEFERRED
    assert restored.harvest_carry_commit_pending is False
    assert adapter.sessions == []
    assert "story-deferred" in journal_kinds(resumed)
    assert "unit-closed" in journal_kinds(resumed)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [path.resolve() for path in worktree_list(project.project)] == [
        project.project.resolve()
    ]
    assert not branch_exists(project.project, failed.branch)
    assert worktree_clean(project.project)


def test_dev_defer_carry_failure_resumes_the_rejected_decision(project, monkeypatch):
    """A carry fault cannot turn a rejected dev result into a verified spec."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                write_src=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
        policy=wt_policy(keep_failed=False, limits=LimitsPolicy(max_dev_attempts=1)),
    )
    real_commit = verify.commit_paths
    failures = 0

    def commit_fails_once(*args, **kwargs):
        nonlocal failures
        message = str(args[1]) if len(args) > 1 else str(kwargs.get("message", ""))
        if message.startswith("chore(deferred-work): carry harvested findings") and failures == 0:
            failures += 1
            raise verify.GitError("commit hook rejects deferred carry")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(verify, "commit_paths", commit_fails_once)

    assert engine.run().crashed

    failed = load_state(engine.run_dir).tasks["1-1-a"]
    assert failed.phase == Phase.DEV_VERIFY
    assert failed.spec_file
    assert failed.harvest_carry_commit_pending is True
    assert "no changes" in (failed.defer_reason or "")
    assert Path(failed.worktree_path).is_dir()
    assert "story-deferred" not in journal_kinds(engine)
    assert "unit-closed" not in journal_kinds(engine)

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    restored = load_state(resumed.run_dir).tasks["1-1-a"]
    assert summary.deferred == 1 and not summary.done
    assert not summary.crashed and not summary.paused
    assert restored.phase == Phase.DEFERRED
    assert restored.harvest_carry_commit_pending is False
    assert adapter.sessions == []
    decisions = [event for event in resumed.journal.entries() if event["kind"] == "dev-decision"]
    assert len(decisions) == 1 and decisions[0]["action"] == "defer"
    assert "resume-defer" in journal_kinds(resumed)
    assert "resume-review" not in journal_kinds(resumed)
    assert "story-deferred" in journal_kinds(resumed)
    assert "unit-closed" in journal_kinds(resumed)
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [path.resolve() for path in worktree_list(project.project)] == [
        project.project.resolve()
    ]
    assert not branch_exists(project.project, failed.branch)
    assert worktree_clean(project.project)


def test_done_isolated_unit_carries_a_gitignored_harvest_after_merge(project):
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.done == 1 and task.phase == Phase.DONE
    assert task.isolated_ledger_carried
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [event["dw_ids"] for event in _harvest_carry_events(engine)] == [["DW-1"]]
    uncommitted = [
        entry for entry in engine.journal.entries() if entry["kind"] == "harvest-carry-uncommitted"
    ]
    assert len(uncommitted) == 1 and uncommitted[0]["dw_ids"] == ["DW-1"]
    assert [path.resolve() for path in worktree_list(project.project)] == [
        project.project.resolve()
    ]


def test_done_isolated_unit_carries_gitignored_harvests_from_every_successful_pass(project):
    """A later review payload cannot erase a retained dev finding before carry."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY]),
            wt_review_effect(
                project,
                "1-1-a",
                clean=True,
                deferred=[_HARVEST_CARRY_LATER],
            ),
        ],
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    expected = [_HARVEST_CARRY["summary"], _HARVEST_CARRY_LATER["summary"]]
    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert [item["title"] for item in task.harvested_deferrals] == expected
    assert [entry.title for entry in _main_harvest_entries(project)] == expected
    assert [event["dw_ids"] for event in _harvest_carry_events(engine)] == [["DW-1", "DW-2"]]


def test_carry_harvest_over_undecodable_main_ledger_pauses_before_the_latch(project):
    """The PUBLISH arm at the isolated carry (DW-231). The main ledger the unit's
    findings are to be re-filed into cannot be read, so the carry pauses the run
    for repair — `RunPaused` at `escalation`, `ledger-read-refused` site
    `harvest-carry`, an `ACTION REQUIRED` notice naming the ledger — and does so
    BEFORE `harvest_carry_commit_pending` is latched: nothing records a commit
    obligation this call never took on, nothing is written, and the phase is
    untouched, so the `defer_reason` re-entry or `_replay_unlatched_ledger_carries`
    re-runs the carry on resume.

    Ablation: delete the `except LedgerReadError` around the carry's
    `read_for_write` and this reds with `LedgerReadError` escaping the call."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.model import PAUSE_ESCALATION

    bad = b"# Deferred Work\n\n### DW-1: bad \xff byte\n\nstatus: open\n"
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_bytes(bad)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[_harvest_record()])
    engine.state.tasks[task.story_key] = task

    with pytest.raises(RunPaused) as excinfo:
        engine._carry_harvested_deferrals(task)

    assert excinfo.value.stage == PAUSE_ESCALATION
    assert excinfo.value.story_key == "1-1-a"
    assert task.harvest_carry_commit_pending is False  # paused BEFORE the latch
    assert project.deferred_work.read_bytes() == bad  # nothing written
    assert _harvest_carry_events(engine) == []
    (refused,) = _rows(engine, "ledger-read-refused")
    assert refused["site"] == "harvest-carry"
    assert refused["ledger"] == str(project.deferred_work) and "not valid UTF-8" in refused["error"]
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert "ACTION REQUIRED" in attention and str(project.deferred_work) in attention
    assert "`bmad-loop resume test-run`" in attention


def test_carry_harvest_over_os_refused_main_ledger_pauses_before_the_latch(project, monkeypatch):
    """The PUBLISH arm at the isolated carry for a read the OS refuses (DW-258),
    the EACCES twin of the DW-231 row above. The main ledger the unit's findings
    are to be re-filed into raises `PermissionError`, so the carry pauses the run
    for repair — `RunPaused` at `escalation`, `ledger-read-refused` site
    `harvest-carry` naming `PermissionError`, an `ACTION REQUIRED` notice naming
    the ledger — BEFORE `harvest_carry_commit_pending` is latched: nothing records
    a commit obligation, nothing is written, no `harvest-carried` row.

    Injected with `conftest.fault_read_text` (selective, never `chmod`; `read_bytes`
    is untouched so the bytes can be asserted unchanged).

    Ablation: narrow the carry's `except` tuple back to `LedgerReadError` and this
    reds with `PermissionError` escaping the call."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.model import PAUSE_ESCALATION

    before = b"# Deferred Work\n"
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_bytes(before)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[_harvest_record()])
    engine.state.tasks[task.story_key] = task
    fault_read_text(monkeypatch, project.deferred_work)

    with pytest.raises(RunPaused) as excinfo:
        engine._carry_harvested_deferrals(task)

    assert excinfo.value.stage == PAUSE_ESCALATION
    assert excinfo.value.story_key == "1-1-a"
    assert task.harvest_carry_commit_pending is False  # paused BEFORE the latch
    assert project.deferred_work.read_bytes() == before  # nothing written
    assert _harvest_carry_events(engine) == []
    (refused,) = _rows(engine, "ledger-read-refused")
    assert refused["site"] == "harvest-carry" and refused["story_key"] == "1-1-a"
    assert refused["ledger"] == str(project.deferred_work)
    assert "PermissionError" in refused["error"] and str(project.deferred_work) in refused["error"]
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert "ACTION REQUIRED" in attention and str(project.deferred_work) in attention
    assert "`bmad-loop resume test-run`" in attention


def test_done_unit_carry_over_undecodable_main_ledger_pauses_and_resume_recarries(project):
    """The carry pause on a FULL isolated run, and the recovery it is shaped for
    (DW-231). The unit's dev session records a finding and files it in the unit's
    own gitignored ledger; after the session, MAIN's ledger turns undecodable. The
    merge lands, the carry cannot read main's ledger and pauses the run — task
    `DONE`, `isolated_ledger_carried` still False, `ledger-read-refused` site
    `harvest-carry`, no `harvest-carried`, main's bytes untouched. After the
    repair, resume finds the merged-but-uncarried unit in
    `_replay_unlatched_ledger_carries`, re-runs the carry (`resume-ledger-carry`,
    then `harvest-carried`), files the entry into main and latches the carry —
    with ZERO sessions re-run.

    Ablation: delete the `except LedgerReadError` around the carry's
    `read_for_write` and the first half reds with `run-crash`."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    bad = b"# Deferred Work\n\n### DW-1: bad \xff byte\n\nstatus: open\n"
    dev = wt_dev_effect(project, "1-1-a", followup_review=False, deferred=[_HARVEST_CARRY])

    def dev_then_corrupt_main(spec):
        result = dev(spec)
        project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
        project.deferred_work.write_bytes(bad)
        return result

    engine, _ = make_engine(project, [dev_then_corrupt_main])

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.paused and not summary.crashed
    assert engine.state.paused_stage == PAUSE_ESCALATION
    assert task.phase == Phase.DONE and task.isolated_ledger_carried is False
    assert [item["title"] for item in task.harvested_deferrals] == [_HARVEST_CARRY["summary"]]
    (refused,) = _rows(engine, "ledger-read-refused")
    assert refused["site"] == "harvest-carry" and refused["story_key"] == "1-1-a"
    assert _harvest_carry_events(engine) == []
    assert _rows(engine, "sweep-bundle-close-refused") == []
    assert "run-crash" not in journal_kinds(engine)
    assert project.deferred_work.read_bytes() == bad

    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    kinds = journal_kinds(resumed)
    assert "resume-ledger-carry" in kinds and "harvest-carried" in kinds
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried is True


def test_carry_harvest_dedupe_stays_status_agnostic(project):
    """A finding the sweep has since CLOSED must not be re-filed by the carry.

    The carry's own pre-scan is the whole on-disk guard, and it has to stay
    status-agnostic, because the batch writer's idempotence scan deliberately is
    NOT: a closed entry with the same marker does not suppress an append there,
    the work having come back. That is right for a fresh defer and wrong for this
    caller, which is re-filing rows an isolated unit already filed once — a row
    the sweep resolved between the unit's write and the merge would come back
    from the dead as a second open entry, and nothing downstream would ever
    reconcile the twins.

    The mid-loop `parse_ledger` re-read this replaced kept the SAME-call dedupe
    status-agnostic too; that half needs no guard here, since every row the batch
    appends is open and its evolving scan therefore sees it.

    Ablation: delete the `if any(... field_line_present ...): continue` pre-filter
    and lean on the batch's open-only scan — a second row appears and this reddens
    on the id list."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    record = _harvest_record()
    dw_id = deferredwork.append_entry(
        project.deferred_work,
        title=record["title"],
        origin=record["origin"],
        location=record["location"],
        source_spec=record["source_spec"],
        reason=record["reason"],
        severity=record["severity"],
    )
    assert dw_id is not None
    assert deferredwork.mark_done(project.deferred_work, dw_id, "2026-06-01", "fixed upstream")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[record])
    engine.state.tasks[task.story_key] = task

    engine._carry_harvested_deferrals(task)

    entries = _main_harvest_entries(project)
    assert [entry.id for entry in entries] == [dw_id]  # the done twin, and nothing beside it
    assert not entries[0].open
    (carried,) = _harvest_carry_events(engine)
    assert carried["dw_ids"] == []
    assert task.harvest_carry_commit_pending is False  # nothing novel, so no latch


def test_carry_harvest_dedupes_a_cross_spec_open_twin_in_the_writer(project):
    """An open cross-spec twin is suppressed by the carry's writer.

    The caller's frozen exact-pair pre-scan cannot match the deliberately
    different source spec, so this reaches the opted-in writer arm.

    Ablation: remove the carry producer's flag and a second open row is filed
    and reported in ``harvest-carried.dw_ids``."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    record = _harvest_record()
    rival = deferredwork.append_entry(
        project.deferred_work,
        title=record["title"],
        origin=record["origin"],
        location=record["location"],
        source_spec="spec-9-9-z.md",
        reason=record["reason"],
        severity=record["severity"],
    )
    assert rival == "DW-1"
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[record])
    engine.state.tasks[task.story_key] = task

    engine._carry_harvested_deferrals(task)

    entries = _main_harvest_entries(project)
    assert [entry.id for entry in entries] == ["DW-1"]
    assert entries[0].open
    (carried,) = _harvest_carry_events(engine)
    assert carried["dw_ids"] == []


def test_carry_harvest_files_fresh_against_a_cross_spec_closed_twin(project):
    """A closed cross-spec twin does not suppress the isolation carry.

    The different source spec bypasses the caller's status-agnostic exact-pair
    guard, while the writer's widened arm remains open-only.

    Ablation: widen the caller pre-scan regardless of status, or remove the
    writer's open guard, and DW-2 is not filed or reported."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    record = _harvest_record()
    rival = deferredwork.append_entry(
        project.deferred_work,
        title=record["title"],
        origin=record["origin"],
        location=record["location"],
        source_spec="spec-9-9-z.md",
        reason=record["reason"],
        severity=record["severity"],
    )
    assert rival == "DW-1"
    assert deferredwork.mark_done(
        project.deferred_work, rival, "2026-06-01", "fixed in another spec"
    )
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[record])
    engine.state.tasks[task.story_key] = task

    engine._carry_harvested_deferrals(task)

    entries = _main_harvest_entries(project)
    assert [entry.id for entry in entries] == ["DW-1", "DW-2"]
    assert not entries[0].open and entries[1].open
    assert deferredwork.field_line_present(entries[1], "source_spec", record["source_spec"])
    (carried,) = _harvest_carry_events(engine)
    assert carried["dw_ids"] == ["DW-2"]


def _replace_with_a_directory(path: Path) -> None:
    """Swap a just-written operand for a DIRECTORY holding one tracked-looking file.

    The shape DW-237 guards against, and the window it has to be staged in. Every
    carry below WRITES its operand a statement or two before publishing it, so a
    directory that was there all along never reaches the commit at all — the write
    would have failed, or (for the board) `_carry_board_advance`'s own `is_file()`
    pre-check would have refused first. What is reachable is the REPLACEMENT: an
    operator, or a half-finished restore, putting a directory at the name inside the
    window between the write and `commit_paths` — the same TOCTOU
    `_carry_board_advance`'s docstring already names as #686. Each row opens that
    window deterministically by wrapping the writer.

    The descendant is what makes the hazard visible: `commit_paths` forces every
    operand LITERAL, and `git add -- <dir>` stages a directory's descendants
    RECURSIVELY, so an unrelated tree would be published under the carry's own
    `chore(...)` message."""
    path.unlink()
    path.mkdir()
    (path / "swept-in.txt").write_text("an unrelated tree\n", encoding="utf-8")


@pytest.mark.parametrize(
    "fault,cause,fragment",
    [
        ("not-a-file", "target-not-a-file", None),
        ("absent", "target-absent", None),
        ("undecodable", "target-undecodable", "not valid UTF-8"),
    ],
)
def test_carry_harvest_refuses_a_durable_unpublishable_ledger(
    project, monkeypatch, fault, cause, fragment
):
    """DW-237 at `_carry_harvested_deferrals`: the publishable-target guard its
    sibling publishers already take, on the operand this one hands to `git add`,
    for each of the three DURABLE causes.

    The refusal never RAISES, where this method's `GitError` can: `may_degrade` asks
    whether git can own the ledger, and a refusal answers a different question — the
    operand is not a publishable file at all — which a replay re-reads and refuses
    identically, so raising would cost the run its `integrate_unit` with nothing left
    to retry. Every other statement in the frame is untouched: the latch clears and
    `harvest-carried` is still journaled.

    The three rows are three different things git would otherwise have done. A
    DIRECTORY is staged recursively (`swept-in.txt` under a `chore(deferred-work):`
    message). An ABSENT tracked ledger — unlinked after the append — is the
    missing-but-TRACKED deletion `commit_paths` deliberately stages, which would
    commit the ledger AWAY. Invalid UTF-8 is the one that, before DW-237's split,
    arrived as `target-unreadable` and fell through: git
    accepts any bytes, so the corrupt ledger reached HEAD; the guard now names it
    `target-undecodable`, a durable cause, and it refuses here like the other two
    while the transient `target-unreadable` still falls through (see the latch row
    below). Every replacement is staged AFTER the append for the reason
    `_replace_with_a_directory` states.

    "No git" is graded at the call as well as on the outcome: a recording wrapper
    around `verify.commit_paths` must see NO call, since an unchanged HEAD alone
    would not tell a refusal from a `git add` that failed or staged read-only.

    Ablation: delete the `refusal = _publication_refusal(...)` branch here and every
    row reds — the directory row on `swept-in.txt` reaching `git ls-files`, the absent
    row on HEAD advancing to the ledger's deletion, the undecodable row on HEAD
    advancing to the corrupt blob — and all three on the `commit_paths` call count.
    Collapse the guard's two ledger-leg `except` arms back into one returning
    `target-unreadable` and the undecodable row alone reds the same way."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    # after the ledger write above: this helper's own `add -A` is what tracks it
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head = git(project.project, "rev-parse", "HEAD")
    ledger_rel = project.deferred_work.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[_harvest_record()])
    engine.state.tasks[task.story_key] = task
    real_append = deferredwork.append_entries

    def append_then_break(ledger, specs):
        ids = real_append(ledger, specs)
        if fault == "not-a-file":
            _replace_with_a_directory(ledger)
        elif fault == "absent":
            ledger.unlink()
        else:
            ledger.write_bytes(UNDECODABLE_LEDGER)
        return ids

    monkeypatch.setattr(deferredwork, "append_entries", append_then_break)
    commits: list[list[Path]] = []
    real_commit = verify.commit_paths

    def recording_commit(repo_root, message, paths, *a, **kw):
        commits.append(list(paths))
        return real_commit(repo_root, message, paths, *a, **kw)

    monkeypatch.setattr(verify, "commit_paths", recording_commit)

    engine._carry_harvested_deferrals(task)

    [refused] = _rows(engine, "harvest-carry-refused")
    assert refused["refuse_cause"] == cause
    assert refused["dw_ids"] == ["DW-1"]
    if fragment is None:
        assert "error" not in refused  # a wrong TYPE or an absence has no fault text
    else:
        assert fragment in refused["error"]  # ...where the decode fault has, and carries it
    assert _rows(engine, "harvest-carry-uncommitted") == []
    # no git ran for the operand: nothing was handed to `commit_paths`, HEAD is
    # untouched, the tracked ledger is still tracked and nothing under it is tracked
    assert commits == []
    assert git(project.project, "rev-parse", "HEAD") == head
    tracked = git(project.project, "ls-files").splitlines()
    assert ledger_rel in tracked
    assert "swept-in.txt" not in tracked
    if fault == "undecodable":
        assert git(project.project, "show", f"HEAD:{ledger_rel}").encode() != UNDECODABLE_LEDGER
    # ...and the frame's own bookkeeping is unchanged by the refusal
    assert [e["dw_ids"] for e in _harvest_carry_events(engine)] == [["DW-1"]]
    assert task.harvest_carry_commit_pending is False
    assert not load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending


def test_carry_harvest_keeps_its_latch_when_the_ledger_becomes_unreadable(project, monkeypatch):
    """The cause the DW-237 guard must NOT short-circuit at this site.

    `target-absent`, `target-not-a-file` and `target-undecodable` are durable on-disk
    shapes a replay reads again and refuses again, so refusing them costs nothing
    (the row above grades all three). `target-unreadable` is
    whatever a probe RAISED — an EACCES parent here, a WinError 64 from a
    registered-but-not-serving UNC provider on the original DW-195/#552 report — and
    the next pass may well not see it. This publisher alone carries a durable
    `harvest_carry_commit_pending` latch, so turning that cause into a refusal would
    journal an advisory success and clear the commit obligation forever. It falls
    through to `may_degrade`/`commit_paths` instead, exactly as it did before the
    guard landed: a TRACKED ledger may not degrade, so the `GitError` is re-raised
    and the latch survives for the replay.

    Both probes are faulted because a real unsearchable parent faults both: `stat` is
    what `unpublishable_target`'s `"ledger"` leg reaches through
    `deferredwork.read_for_write`, and `lstat` is `commit_paths`' own presence probe
    since DW-239. Injected AFTER the append for the reason
    `_replace_with_a_directory` states — a ledger unreadable from the start never
    produces a carry to publish.

    Ablation: delete the `refusal[0] == "target-unreadable"` filter at this site and
    this reds on every assertion — the call returns cleanly, journals
    `harvest-carry-refused`, and `harvest_carry_commit_pending` comes back False with
    the commit obligation gone."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    # after the ledger write above: this helper's own `add -A` is what tracks it
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    ledger_rel = project.deferred_work.relative_to(project.project).as_posix()
    assert verify.path_tracked(project.project, ledger_rel)  # so it may NOT degrade
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[_harvest_record()])
    engine.state.tasks[task.story_key] = task
    engine._save()
    real_append = deferredwork.append_entries

    def append_then_fault(ledger, specs):
        ids = real_append(ledger, specs)
        for probe in ("stat", "lstat"):
            fault_metadata_probe(monkeypatch, ledger.resolve(), probe)
        return ids

    monkeypatch.setattr(deferredwork, "append_entries", append_then_fault)

    with pytest.raises(verify.GitError, match="no exact commit operand remains"):
        engine._carry_harvested_deferrals(task)

    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending
    assert "harvest-carry-refused" not in journal_kinds(engine)
    assert "harvest-carried" not in journal_kinds(engine)


@pytest.mark.parametrize("family", ["ledger", "store"])
@pytest.mark.parametrize("fault", NUL_PATH_RESOLVE_FAULTS)
def test_publication_refusal_folds_a_value_error_from_the_resolve(
    project, monkeypatch, fault, family
):
    """The `ValueError` CLASS of `_publication_refusal`'s resolve `except` tuple,
    driven on its own (DW-275), at the pure-helper layer four of the five publishers
    fold through.

    `Path.resolve()` raises `ValueError` for an embedded NUL (`lstat: embedded null
    character in path` on 3.12+; `embedded null byte` on 3.11) and
    `UnicodeEncodeError` (a `ValueError` subclass) for a lone surrogate outside the
    `surrogateescape` range on CPython 3.11-3.14 POSIX, and the
    two-class tuple that stood here let both escape best-effort bookkeeping whose
    whole degrade discipline exists to prevent exactly that. The fold lands on
    `target-unreadable` with `str(e)` as its text — the same transient cause the
    `OSError`/`RuntimeError` classes take, for the reason the docstring gives: a
    caller reads the cause alone and never asks which call produced it.

    INJECTED through `refuse_to_resolve(..., error=)` rather than driven with a real
    NUL so the row holds on every supported interpreter and platform:
    `ntpath.realpath` tolerates a NUL, so neither is a cross-platform driver at the
    publisher. The real-driver sibling below shows both stand-ins match what
    `Path.resolve()` actually raises on POSIX.
    Parametrized over both families for the SHAPE only: the fold sits ahead of the
    family leg, so `family` never reaches anything on this arm — which is what
    `never` grades.

    Ablation, per class: delete `ValueError` ALONE from `_publication_refusal`'s
    `except (OSError, RuntimeError, ValueError)` and both rows red with the injected
    fault escaping the helper; the `OSError`/`RuntimeError` rows in
    `tests/test_sweep.py` and `tests/test_cli.py` stay green, which is why a per-class
    row is the only honest one for a multi-class handler."""
    ledger = project.deferred_work
    refuse_to_resolve(monkeypatch, ledger, error=fault)

    def never(*_a, **_k):
        raise AssertionError("the family leg was asked about an unresolvable target")

    monkeypatch.setattr(verify, "unpublishable_target", never)

    assert _publication_refusal(ledger, family) == ("target-unreadable", str(fault))


@pytest.mark.skipif(sys.platform == "win32", reason="ntpath.realpath tolerates a NUL")
@pytest.mark.parametrize(
    "tail,fragment",
    [
        pytest.param("\0x", "embedded null", id="nul"),
        pytest.param("\ud800", "surrogates not allowed", id="lone-surrogate"),
    ],
)
def test_publication_refusal_folds_a_real_nul_path_on_posix(project, tail, fragment):
    """The real faults behind the two injected rows above, on the one platform where
    they ARE drivers (DW-275): a ledger path with an embedded NUL, and one with a lone
    surrogate outside the `surrogateescape` range, no stub, each fold into
    `target-unreadable` carrying CPython's own text — which is what shows the
    `NUL_PATH_RESOLVE_FAULTS` stand-ins match what `Path.resolve()` actually raises.

    The NUL leg asserts the shared `embedded null` fragment rather than the full
    wording because CPython 3.11 says `embedded null byte` where 3.12+ says
    `lstat: embedded null character in path`, and 3.11 is the `requires-python`
    floor and a CI leg.

    Ablation: delete `ValueError` from `_publication_refusal`'s resolve arm and both
    legs red with the fault escaping the helper."""
    ledger = Path(f"{project.deferred_work}{tail}")

    refusal = _publication_refusal(ledger, "ledger")

    assert refusal is not None
    cause, error = refusal
    assert cause == "target-unreadable"
    assert error is not None and fragment in error


@pytest.mark.parametrize(
    "fault,cause,fragment",
    [
        ("not-a-file", "target-not-a-file", None),
        ("absent", "target-absent", None),
        ("undecodable", "target-undecodable", "not valid UTF-8"),
    ],
)
def test_carry_story_deferred_closes_refuses_a_durable_unpublishable_ledger(
    project, monkeypatch, fault, cause, fragment
):
    """The same guard at `_carry_story_deferred_closes`, whose commit was already
    best effort — a refusal joins the `-uncommitted` row rather than replacing it,
    because the two name different operator repairs. Every cause refuses here, the
    three durable ones driven the way the harvest row above drives them: a
    directory `git add` would stage recursively, a tracked ledger unlinked after
    the write whose DELETION `commit_paths` would stage, and invalid UTF-8 git would
    accept as any other bytes.

    Ablation: delete this site's `refusal` branch and every row reds — the
    directory row as `swept-in.txt` reaches `git ls-files` under a
    `chore(deferred-work):` message, the absent row as HEAD advances to the
    ledger's deletion, the undecodable row as HEAD advances to the corrupt blob."""
    write_ledger(project, {"DW-1": "open"})
    # after the ledger write above: this helper's own `add -A` is what tracks it
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head = git(project.project, "rev-parse", "HEAD")
    ledger_rel = project.deferred_work.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, story_closes_intended=["DW-1"])
    engine.state.tasks[task.story_key] = task
    real_mark = deferredwork.mark_done_many_reopenable

    def mark_then_break(ledger, *a, **kw):
        ids = real_mark(ledger, *a, **kw)
        if fault == "not-a-file":
            _replace_with_a_directory(ledger)
        elif fault == "absent":
            ledger.unlink()
        else:
            ledger.write_bytes(UNDECODABLE_LEDGER)
        return ids

    monkeypatch.setattr(deferredwork, "mark_done_many_reopenable", mark_then_break)

    engine._carry_story_deferred_closes(task)

    [refused] = _rows(engine, "story-deferred-close-carry-refused")
    assert refused["refuse_cause"] == cause and refused["dw_ids"] == ["DW-1"]
    if fragment is None:
        assert "error" not in refused  # a wrong TYPE or an absence has no fault text
    else:
        assert fragment in refused["error"]
    assert _rows(engine, "story-deferred-close-carry-uncommitted") == []
    assert git(project.project, "rev-parse", "HEAD") == head
    tracked = git(project.project, "ls-files").splitlines()
    assert ledger_rel in tracked
    assert "swept-in.txt" not in tracked
    if fault == "undecodable":
        assert git(project.project, "show", f"HEAD:{ledger_rel}").encode() != UNDECODABLE_LEDGER
    # the `-carried` row still lands: the flips are on disk, only the commit is not
    assert [e["dw_ids"] for e in _rows(engine, "story-deferred-close-carried")] == [["DW-1"]]


@pytest.mark.parametrize("fault_mode", ["decode", "stat", "read_text"])
def test_carry_harvest_over_a_main_ledger_corrupted_under_the_lock_pauses(
    project, monkeypatch, fault_mode
):
    """The writer's own locked re-read at the isolated harvest carry (DW-259).
    The carry's pre-read succeeds. Decode rows corrupt main's bytes before
    `append_entries`; OS rows keep them valid and refuse metadata/text access
    under its real lock. The mutator raises ahead of any write.
    The engine routes it exactly as the pre-read's fault — `RunPaused` at
    `escalation`, `ledger-read-refused` site `harvest-carry-append-locked`, no
    `harvest-carried`, main's bytes untouched — rather than letting a bare
    `LedgerReadError` end the run. The commit latch was already set by then,
    which is fine: a replay retries the append and the latched commit with it.

    Ablation: delete the `except LedgerReadError` around the carry's
    `append_entries` and this reds with `LedgerReadError` escaping the call."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.model import PAUSE_ESCALATION

    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, harvested_deferrals=[_harvest_record()])
    engine.state.tasks[task.story_key] = task
    phase = task.phase
    if fault_mode == "decode":
        expected = UNDECODABLE_LEDGER
        real_append = deferredwork.append_entries

        def corrupt_then_append(ledger, *a, **kw):
            ledger.write_bytes(UNDECODABLE_LEDGER)
            return real_append(ledger, *a, **kw)

        monkeypatch.setattr(deferredwork, "append_entries", corrupt_then_append)
    else:
        expected = fault_locked_ledger_read(monkeypatch, project.deferred_work, fault_mode)

    with pytest.raises(RunPaused) as excinfo:
        engine._carry_harvested_deferrals(task)

    assert excinfo.value.stage == PAUSE_ESCALATION
    assert excinfo.value.story_key == "1-1-a"
    saved = load_state(engine.run_dir).tasks[task.story_key]
    assert saved.phase == task.phase == phase
    assert saved.harvested_deferrals == [_harvest_record()]
    assert saved.harvest_carry_commit_pending
    assert task.harvest_carry_commit_pending is True  # latched ahead of the write; a replay retries
    assert project.deferred_work.read_bytes() == expected  # nothing written
    assert _harvest_carry_events(engine) == []
    (refused,) = _rows(engine, "ledger-read-refused")
    assert refused["site"] == "harvest-carry-append-locked"
    assert (
        refused["ledger"] == str(project.deferred_work)
        and ("not valid UTF-8" if fault_mode == "decode" else "PermissionError") in refused["error"]
    )
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert "ACTION REQUIRED" in attention and str(project.deferred_work) in attention
    assert "`bmad-loop resume test-run`" in attention


@pytest.mark.parametrize("fault_mode", ["decode", "stat", "read_text"])
def test_carry_story_deferred_closes_over_an_undecodable_main_ledger_pauses(
    project, monkeypatch, fault_mode
):
    """The close carry has no pre-read of its own: `mark_done_many_reopenable`'s
    locked `read_for_write` is the only authoritative read. Decode rows corrupt
    main's bytes before the mutator (DW-259); OS rows keep them valid and refuse
    metadata/text access under its real lock (DW-279). Either raises ahead of
    any write. The engine routes
    it as a repair pause — `RunPaused` at `escalation`, `ledger-read-refused`
    site `story-close-carry-locked`, no `story-deferred-close-carried`, no
    commit, main's bytes untouched — rather than a bare `LedgerReadError`. A
    pause leaves `isolated_ledger_carried` False, so
    `_replay_unlatched_ledger_carries` re-runs the whole carry hook on resume.

    Ablation: delete the `except LedgerReadError` around the close carry's
    `mark_done_many_reopenable` and this reds with `LedgerReadError` escaping
    the call."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.model import PAUSE_ESCALATION

    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head = git(project.project, "rev-parse", "HEAD")
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, story_closes_intended=["DW-1"])
    engine.state.tasks[task.story_key] = task
    phase = task.phase
    if fault_mode == "decode":
        expected = UNDECODABLE_LEDGER
        real_mark = deferredwork.mark_done_many_reopenable

        def corrupt_then_mark(ledger, *a, **kw):
            ledger.write_bytes(UNDECODABLE_LEDGER)
            return real_mark(ledger, *a, **kw)

        monkeypatch.setattr(deferredwork, "mark_done_many_reopenable", corrupt_then_mark)
    else:
        expected = fault_locked_ledger_read(monkeypatch, project.deferred_work, fault_mode)

    with pytest.raises(RunPaused) as excinfo:
        engine._carry_story_deferred_closes(task)

    assert excinfo.value.stage == PAUSE_ESCALATION
    assert excinfo.value.story_key == "1-1-a"
    saved = load_state(engine.run_dir).tasks[task.story_key]
    assert saved.phase == task.phase == phase
    assert saved.story_closes_intended == ["DW-1"]
    assert not saved.isolated_ledger_carried
    assert task.isolated_ledger_carried is False
    assert project.deferred_work.read_bytes() == expected  # nothing written
    assert _rows(engine, "story-deferred-close-carried") == []
    assert _rows(engine, "story-deferred-close-carry-refused") == []
    assert git(project.project, "rev-parse", "HEAD") == head  # no commit
    (refused,) = _rows(engine, "ledger-read-refused")
    assert refused["site"] == "story-close-carry-locked"
    assert (
        refused["ledger"] == str(project.deferred_work)
        and ("not valid UTF-8" if fault_mode == "decode" else "PermissionError") in refused["error"]
    )
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert "ACTION REQUIRED" in attention and str(project.deferred_work) in attention
    assert "`bmad-loop resume test-run`" in attention


def _in_place_policy(*, limits: LimitsPolicy | None = None):
    """`wt_policy`'s mirror: the live mode a mid-pause `isolation = "none"` edit
    leaves behind, with everything else identical so the two rows differ in one
    field only. ``limits`` mirrors `wt_policy`'s own knob, for the row that has to
    reach `max_review_cycles` exhaustion instead of the damped force-converge."""
    return Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
        limits=limits if limits is not None else LimitsPolicy(),
    )


def test_defer_under_a_recorded_mount_carries_the_harvest_after_an_isolation_flip(
    project, monkeypatch
):
    """`_defer` routes on the tree in hand, not on live policy alone.

    `_finish_inflight` picks its arms on `mounted = bool(task.worktree_path)` and
    reopens a recorded mount REGARDLESS of live policy — an accepted continuation owns
    the verified work in that tree. So a run whose `scm.isolation` was edited
    `"worktree" -> "none"` while it was paused re-enters this decision with the
    workspace swapped onto a mount while `self._isolated` answers False. Gated on
    policy alone, the in-place arm then reset the MAIN repo and skipped
    `_carry_harvested_deferrals` entirely, and `_integrate_unit` deleted the mount on
    the way out: the unit's harvested findings had no durable home left, and a ledger
    row nothing will re-file is invisible to every later sweep.

    `rolled` is the positive control and the discriminator — this row would also pass
    on an engine that simply did nothing, so it pins WHICH arm ran, not merely that the
    harvest survived.

    Ablation: restore the bare `if self._isolated:` gate and this reddens on an empty
    ledger, with the main-repo rollback recorded instead."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [], policy=_in_place_policy())
    assert engine._isolated is False  # MEASURED: live policy really says in place
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.REVIEW_VERIFY,  # the phase the budget-exhausted defer fires from
        worktree_path=str(project.project / ".bmad-loop" / "runs" / "test-run" / "wt" / "1-1-a"),
        baseline_commit=rev_parse_head(project.project),
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    rolled: list[str] = []
    monkeypatch.setattr(engine, "_rollback_or_pause", lambda t: rolled.append(t.story_key))

    engine._defer(task, "review did not converge within budget")

    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [event["dw_ids"] for event in _harvest_carry_events(engine)] == [["DW-1"]]
    assert rolled == []  # no reset into the main repo under a live mount
    assert task.phase == Phase.DEFERRED


def test_defer_recovery_note_under_a_recorded_mount_names_the_branch_not_a_merge(project):
    """The notice `_record_defer` emits two lines after `_defer` picked its arm must
    pick the SAME arm. Selected on live policy alone, the flipped-policy defer above
    printed the in-place `git -C <mount> merge --no-edit <ref>` — a command aimed at
    a directory `_integrate_unit` deletes on the way out with `keep_failed` off, and
    with it on, a notice that never names the branch holding the latest failed work.
    An earlier in-worktree dev-retry rollback parks `preserve_ref` on the shared
    refs (#333: the ref is not isolation-scoped), so both facts are live at once.

    Ablation: restore the bare `if self._isolated:` gate in `_defer_recovery_note`
    and this reddens on the merge line, then on the missing branch."""
    engine, _ = make_engine(project, [], policy=_in_place_policy())
    assert engine._isolated is False  # MEASURED: live policy really says in place
    assert engine.policy.scm.keep_failed is True
    ref = "attempt-preserve/test-run-0badc0de"
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        worktree_path=str(project.project / ".bmad-loop" / "runs" / "test-run" / "wt" / "1-1-a"),
        branch="bmad-loop/1-1-a",
        preserve_ref=ref,
    )

    note = engine._defer_recovery_note(task)

    assert "merge --no-edit" not in note
    assert "failed work kept on branch `bmad-loop/1-1-a`" in note
    assert f"an earlier rolled-back attempt is parked at `{ref}`" in note


def test_defer_with_no_recorded_mount_still_takes_the_in_place_arm(project, monkeypatch):
    """The other half of the widened gate. `or task.worktree_path` must not swallow the
    ordinary in-place defer, whose whole job is the rollback the isolated arm skips —
    an in-place task carries `""`, and nothing else about this row differs from its
    sibling above.

    Ablation: widen the gate to an unconditional `True` (or drop the `worktree_path`
    truthiness test so `Path("")` logic creeps back in) and this reddens on an
    un-rolled-back tree and a harvest carried where none should be."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [], policy=_in_place_policy())
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.REVIEW_VERIFY,
        baseline_commit=rev_parse_head(project.project),
        harvested_deferrals=[_harvest_record()],
    )
    assert task.worktree_path == ""  # MEASURED: the discriminator is the empty one
    engine.state.tasks[task.story_key] = task
    rolled: list[str] = []
    monkeypatch.setattr(engine, "_rollback_or_pause", lambda t: rolled.append(t.story_key))

    engine._defer(task, "review did not converge within budget")

    assert rolled == ["1-1-a"]  # the in-place reset DID run
    assert _harvest_carry_events(engine) == []  # and no unit ledger was carried
    assert task.phase == Phase.DEFERRED


def test_defer_under_live_isolation_with_no_mount_yet_keeps_the_isolated_arm(project, monkeypatch):
    """Isolation can be LIVE with no mount recorded — a defer reached before
    `run_isolated` stores the path. That shape must keep the isolated arm rather than
    fall through to a main-repo reset, which is why the gate is
    `self._isolated OR worktree_path` and not the path alone.

    Ablation: narrow the gate to `if task.worktree_path:` and this reddens on a
    rollback that should never have run."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])  # wt_policy: isolation IS live
    assert engine._isolated is True
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.REVIEW_VERIFY,
        baseline_commit=rev_parse_head(project.project),
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    rolled: list[str] = []
    monkeypatch.setattr(engine, "_rollback_or_pause", lambda t: rolled.append(t.story_key))

    engine._defer(task, "review did not converge within budget")

    assert rolled == []
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]


def test_review_timeout_salvage_refused_under_a_recorded_mount_after_an_isolation_flip(
    project,
):
    """`_salvage_review_timeout` routes on the tree in hand, not on live policy alone.

    The third member of the pair `_defer` and `_run_story` already select on. An
    accepted continuation reopens the recorded mount REGARDLESS of live policy —
    `_finish_inflight` swaps `self.workspace` onto it, and `self._isolated` is a
    read-only property over LIVE policy with no setter anywhere — so a run whose
    `scm.isolation` was edited `"worktree" -> "none"` while it was paused reaches this
    decision mounted with `self._isolated` False. Gated on policy alone, salvage then
    committed the mounted work for `_integrate_unit` to merge out: a timed-out review
    landing DONE-and-merged, where the identical work under unchanged policy defers
    with the unit's worktree and diff kept for review.

    The bytes assertion is the discriminator, not the return value. The `in-review`
    arm performs REPAIR WRITES the mounted path never performs — `reset_spec_status`
    to `done` and `strip_auto_run_result` — and they fire before any later verify gate
    could turn the answer back to False on its own; a return-value-only row would pass
    for that unrelated reason.

    Ablation: restore `if self._isolated or not task.spec_file:` and this reddens on a
    spec rewritten to `done` with its terminal marker stripped."""
    write_sprint(project, {"1-1-a": "done"})
    sp = project.implementation_artifacts / "spec-1-1-a.md"
    sp.parent.mkdir(parents=True, exist_ok=True)
    # `in-review` is the mid-review interrupt the salvage arm repairs forward; the
    # terminal marker is the second thing it strips.
    write_spec(sp, "in-review", rev_parse_head(project.project), prose_status="done")
    before = sp.read_text()
    engine, _ = make_engine(project, [], policy=_in_place_policy())
    assert engine._isolated is False  # MEASURED: live policy really says in place
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.REVIEW_VERIFY,  # the phase the review loop calls salvage from
        spec_file=str(sp),
        worktree_path=str(project.project / ".bmad-loop" / "runs" / "test-run" / "wt" / "1-1-a"),
    )

    assert engine._salvage_review_timeout(task, SessionResult(status="timeout")) is False
    assert sp.read_text() == before  # no repair write into a story the mount owns


def test_budget_exhausted_rescue_defers_under_a_recorded_mount_after_an_isolation_flip(
    project,
):
    """The budget-exhaustion rescue picks the same arm as the defer it replaces.

    `test_budget_exhausted_finalized_work_commits`'s harness, with one field added: the
    task carries the attempt's mount while live policy answers "in place" — exactly
    what `_finish_inflight` leaves after an `isolation` flip across a resume, since it
    sets only `self.workspace` and `self._isolated` keeps reading live policy. Selected
    on policy alone, the rescue committed a story that never converged; `_commit` lands
    in the mount and `_integrate_unit` merges that unit branch out to the target, so
    the outcome inverts — DONE-and-merged instead of DEFERRED with the unit's worktree
    and patch preserved.

    The gate is inline in `_review_and_commit`, so a full sandbox run is the lowest
    layer that reaches it: the loop has to actually exhaust `max_review_cycles` with a
    finalized, verify-green tree still recommending a follow-up (`max_followup_reviews`
    pinned high, or the damping converges the story before exhaustion and this row
    never reaches the branch under test).

    `review_cycle == 3` is the premise control — without it a story that deferred for
    any earlier reason would satisfy the outcome assertions.

    Ablation: restore `if refileable_followup and not self._isolated:` and this reddens
    on a DONE task with a fresh commit at HEAD."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head_before = rev_parse_head(project.project)
    mount = project.project / ".bmad-loop" / "runs" / "test-run" / "wt" / "1-1-a"
    box: list[Engine] = []
    dev = wt_dev_effect(project, "1-1-a")

    def dev_then_record_the_mount(spec):
        # The reopened mount, recorded on the task, is all `_finish_inflight` leaves
        # behind for the review loop to read; recording it after dispatch keeps
        # `_run_story` out of the row so the gate under test is the only selector.
        result = dev(spec)
        box[0].state.tasks["1-1-a"].worktree_path = str(mount)
        return result

    engine, _ = make_engine(
        project,
        [dev_then_record_the_mount]
        + [wt_review_effect(project, "1-1-a", clean=False) for _ in range(3)],
        policy=_in_place_policy(limits=LimitsPolicy(max_followup_reviews=99)),
    )
    box.append(engine)
    assert engine._isolated is False  # MEASURED: live policy really says in place

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert task.review_cycle == 3  # MEASURED: the budget really was exhausted
    assert task.worktree_path == str(mount)  # and the mount really was in hand
    assert summary.deferred == 1 and summary.done == 0 and not summary.paused
    assert task.phase == Phase.DEFERRED
    assert not task.commit_sha
    assert rev_parse_head(project.project) == head_before  # nothing was committed
    assert "review-budget-committed" not in journal_kinds(engine)


def test_tracked_harvest_carry_commit_failure_propagates(project, monkeypatch):
    """A tracked ledger persistence fault cannot be reported as a completed carry."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task

    def commit_fails(*args, **kwargs):
        raise verify.GitError("index lock blocks tracked ledger carry")

    monkeypatch.setattr(verify, "commit_paths", commit_fails)

    with pytest.raises(verify.GitError, match="index lock"):
        engine._carry_harvested_deferrals(task)

    assert "harvest-carried" not in journal_kinds(engine)
    assert "harvest-carry-uncommitted" not in journal_kinds(engine)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending


def test_uncertain_harvest_ledger_keeps_its_pending_commit(project, monkeypatch):
    """Resolution uncertainty cannot turn a tracked carry into advisory success."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    record = _harvest_record()
    deferredwork.append_entry(
        project.deferred_work,
        title=record["title"],
        origin=record["origin"],
        location=record["location"],
        source_spec=record["source_spec"],
        reason=record["reason"],
        severity=record["severity"],
    )
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[record],
        harvest_carry_commit_pending=True,
    )
    engine.state.tasks[task.story_key] = task
    engine._save()
    refuse_to_resolve(monkeypatch, project.deferred_work)

    with pytest.raises(verify.GitError, match="no exact commit operand remains"):
        engine._carry_harvested_deferrals(task)

    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending
    assert "harvest-carried" not in journal_kinds(engine)
    assert "harvest-carry-uncommitted" not in journal_kinds(engine)


def test_untracked_nonignored_harvest_carry_commit_failure_propagates(project, monkeypatch):
    """An ordinary new ledger is committable, so its git failure is fatal too."""
    engine, _ = make_engine(project, [])
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task

    def commit_fails(*args, **kwargs):
        raise verify.GitError("status fails for untracked ledger carry")

    monkeypatch.setattr(verify, "commit_paths", commit_fails)

    with pytest.raises(verify.GitError, match="untracked ledger"):
        engine._carry_harvested_deferrals(task)

    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert rel in verify.untracked_files(project.project)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending
    assert "harvest-carry-uncommitted" not in journal_kinds(engine)


def test_external_harvest_carry_commit_failure_degrades(project, tmp_path, monkeypatch):
    """A configured external ledger remains an advisory, non-git artifact."""
    external_paths = ProjectPaths(
        project=project.project,
        implementation_artifacts=tmp_path / "external-artifacts",
        planning_artifacts=project.planning_artifacts,
        output_folder=project.output_folder,
        repo_root=project.repo_root,
    )
    engine, _ = make_engine(external_paths, [])
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task

    def commit_fails(*args, **kwargs):
        raise verify.GitError("external ledger cannot be committed")

    monkeypatch.setattr(verify, "commit_paths", commit_fails)

    engine._carry_harvested_deferrals(task)

    restored = load_state(engine.run_dir).tasks[task.story_key]
    assert restored.harvest_carry_commit_pending is False
    assert [entry.title for entry in _main_harvest_entries(external_paths)] == [
        _HARVEST_CARRY["summary"]
    ]
    uncommitted = [
        event for event in engine.journal.entries() if event["kind"] == "harvest-carry-uncommitted"
    ]
    assert len(uncommitted) == 1 and uncommitted[0]["dw_ids"] == ["DW-1"]


def test_host_loss_after_harvest_append_replays_the_pending_commit(project, monkeypatch):
    """The commit intent is durable before the append can mutate the ledger.

    The carry files its whole batch in ONE `append_entries` call (#286/#469), so
    that is where a host loss lands; `append_entry` is no longer on this path and
    patching it would inject nothing."""
    from bmad_loop import deferredwork

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    # A consumed source: no worktree on disk, and the target holds the unit.
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        commit_sha=rev_parse_head(project.project),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine.journal.append(
        "unit-merged",
        story_key=task.story_key,
        branch=task.branch,
        target="main",
    )
    real_append = deferredwork.append_entries

    def append_then_host_dies(*args, **kwargs):
        real_append(*args, **kwargs)
        raise SystemExit("host died after ledger append")

    monkeypatch.setattr(deferredwork, "append_entries", append_then_host_dies)
    with pytest.raises(SystemExit, match="host died"):
        engine._carry_harvested_deferrals(task)

    failed = load_state(engine.run_dir).tasks[task.story_key]
    assert failed.harvest_carry_commit_pending is True
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]

    monkeypatch.setattr(deferredwork, "append_entries", real_append)
    resumed, _ = resume_engine(project, engine)
    after_story: list[str] = []
    monkeypatch.setattr(
        resumed,
        "_after_story",
        lambda restored_task: after_story.append(restored_task.story_key),
    )
    resumed._replay_unlatched_ledger_carries()

    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert resumed.state.tasks[task.story_key].isolated_ledger_carried is True
    assert restored.harvest_carry_commit_pending is False
    assert restored.isolated_ledger_carried is True
    assert after_story == [task.story_key]
    assert worktree_clean(project.project)
    assert "carry harvested findings from 1-1-a" in git(project.project, "log", "-1", "--format=%s")


@pytest.mark.parametrize("phase", [Phase.DONE, Phase.AWAITING_OPERATOR, Phase.DEFERRED])
def test_tracked_harvest_carry_commit_failure_retries_its_pending_commit(
    project, monkeypatch, phase
):
    """A failed commit remains replayable after provenance dedupes its append."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    # A consumed source: no worktree on disk, and the target holds the unit.
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=phase,
        worktree_path=str(worktree),
        commit_sha=rev_parse_head(project.project),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    if phase in (Phase.DONE, Phase.AWAITING_OPERATOR):
        engine.journal.append(
            "unit-merged",
            story_key=task.story_key,
            branch=task.branch,
            target="main",
        )
    real_commit = verify.commit_paths

    def commit_fails(*args, **kwargs):
        raise verify.GitError("commit hook rejects tracked carry")

    monkeypatch.setattr(verify, "commit_paths", commit_fails)
    with pytest.raises(verify.GitError, match="commit hook"):
        engine._carry_harvested_deferrals(task)

    failed = load_state(engine.run_dir).tasks[task.story_key]
    assert failed.harvest_carry_commit_pending is True
    assert failed.isolated_ledger_carried is False

    monkeypatch.setattr(verify, "commit_paths", real_commit)
    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()

    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert restored.harvest_carry_commit_pending is False
    assert restored.isolated_ledger_carried is (phase != Phase.DEFERRED)
    assert "resume-ledger-carry" in journal_kinds(resumed)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert "carry harvested findings from 1-1-a" in git(project.project, "log", "-1", "--format=%s")


_OPERATOR_LEDGER_LINE = "Operator note: triage the timeout rows on Friday."


def _reject_ledger_commits(project):
    """A native `pre-commit` hook that rejects any commit staging the MAIN ledger —
    the real-world shape of a carry commit a lint/secret hook says no to. Gated on
    the staged path so the run's other commits (none of which stage the ledger)
    still land."""
    rel = project.deferred_work.relative_to(project.project).as_posix()
    hooks = project.project / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        f'if git diff --cached --name-only | grep -qx "{rel}"; then\n'
        '  echo "ledger commits rejected" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    return hook


def _append_own_row(ledger: Path) -> None:
    """This task's harvested row, as an earlier pass whose commit failed left it."""
    record = _harvest_record()
    deferredwork.append_entries(
        ledger,
        [
            deferredwork.EntrySpec(
                title=record["title"],
                origin=record["origin"],
                location=record["location"],
                source_spec=record["source_spec"],
                reason=record["reason"],
                severity=record["severity"],
                cross_spec_dedupe=True,
            )
        ],
    )


def _latched_own_carry(project):
    """A tracked `# Deferred Work` ledger at HEAD, this task's harvested row appended
    on disk by an earlier pass whose commit failed, and the latch set — the exact
    state a latch-only replay starts from."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    _append_own_row(project.deferred_work)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
        harvest_carry_commit_pending=True,
    )
    engine.state.tasks[task.story_key] = task
    engine._save()
    return engine, task


def _index_entry(project) -> str:
    rel = project.deferred_work.relative_to(project.project).as_posix()
    return git(project.project, "ls-files", "-s", "--", rel)


def test_harvest_carry_replay_pauses_over_an_operator_ledger_edit(project):
    """DW-355: a latch-only replay must not sweep an operator's ledger edit into the
    carry commit.

    The carry commit is rejected by a real pre-commit hook, the run crashes with the
    rows on disk and the latch set, and while it is down the operator edits the
    tracked ledger. The `bmad-loop resume` re-entry of `_defer` dedupes to
    `carried == []`, so its commit is latch-only: with the hook fixed it would now
    succeed, and it would commit the whole working-tree ledger — so it pauses for the
    operator instead. Once the operator reverts their line, the next resume completes
    the defer, and the carry commit adds only the harvested row."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                write_src=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
        policy=wt_policy(keep_failed=False, limits=LimitsPolicy(max_dev_attempts=1)),
    )
    hook = _reject_ledger_commits(project)

    assert engine.run().crashed

    failed = load_state(engine.run_dir).tasks["1-1-a"]
    assert failed.phase == Phase.DEV_VERIFY
    assert failed.harvest_carry_commit_pending is True
    assert "carry harvested findings" not in git(project.project, "log", "--format=%s")
    own_bytes = project.deferred_work.read_bytes()
    assert _HARVEST_CARRY["summary"] in own_bytes.decode("utf-8")

    # While the run is down the operator fixes their hook and edits the tracked
    # ledger (unstaged). Removing the hook first is what makes this an ablation-grade
    # row: without the proof the resumed commit SUCCEEDS, carrying their line.
    hook.unlink()
    project.deferred_work.write_text(
        own_bytes.decode("utf-8").replace(
            "# Deferred Work\n", f"# Deferred Work\n\n{_OPERATOR_LEDGER_LINE}\n", 1
        ),
        encoding="utf-8",
    )
    edited = project.deferred_work.read_bytes()
    head = rev_parse_head(project.project)

    paused_engine, adapter = resume_engine(project, engine)
    summary = paused_engine.run()

    assert summary.paused and not summary.crashed and summary.deferred == 0
    assert "resume-defer" in journal_kinds(paused_engine)
    assert rev_parse_head(project.project) == head
    assert project.deferred_work.read_bytes() == edited  # neither committed nor modified
    assert not worktree_clean(project.project)
    (dirt,) = _rows(paused_engine, "harvest-carry-foreign-dirt")
    assert dirt["story_key"] == "1-1-a"
    assert dirt["ledger"] == str(project.deferred_work)
    assert "error" not in dirt  # real dirt, not a probe fault
    assert _rows(paused_engine, "harvest-carried") == []
    assert_multiline_notice_keeps_its_lines(
        paused_engine.run_dir,
        "ACTION REQUIRED: deferred-work ledger has foreign changes for 1-1-a",
        paused_engine.state.paused_reason,
    )
    paused = load_state(paused_engine.run_dir).tasks["1-1-a"]
    assert paused.harvest_carry_commit_pending is True
    assert paused.phase != Phase.DEFERRED
    assert adapter.sessions == []

    # The operator reverts their line; the carry completes.
    project.deferred_work.write_bytes(own_bytes)
    resumed, adapter = resume_engine(project, paused_engine)
    summary = resumed.run()

    restored = load_state(resumed.run_dir).tasks["1-1-a"]
    assert summary.deferred == 1 and not summary.crashed and not summary.paused
    assert restored.phase == Phase.DEFERRED
    assert restored.harvest_carry_commit_pending is False
    assert adapter.sessions == []
    added = _carry_commit_adds(project)
    assert f"### DW-1: {_HARVEST_CARRY['summary']}" in added
    assert not any(_OPERATOR_LEDGER_LINE in line for line in added)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert worktree_clean(project.project)


def _carry_commit_adds(project) -> list[str]:
    """The ledger lines the (one) carry commit added."""
    (carry_sha,) = git(
        project.project, "log", "--format=%H", "--grep", "carry harvested findings"
    ).split()
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert git(project.project, "show", "--format=", "--name-only", carry_sha).split() == [rel]
    return [
        line[1:]
        for line in git(project.project, "show", "--format=", carry_sha, "--", rel).splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


def test_merged_unit_carry_replay_pauses_over_an_operator_ledger_edit(project, monkeypatch):
    """DW-355 on the post-merge replay leg: `_replay_unlatched_ledger_carries` re-runs
    a merged unit's terminal-composite carry, which dedupes to a latch-only commit and
    must pause over an operator's edit rather than commit it. Once the line is
    reverted, the next replay carries the unit and commits only the harvested row."""
    from bmad_loop.engine import RunPaused

    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    # A consumed source: no worktree on disk, and the target holds the unit.
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        commit_sha=rev_parse_head(project.project),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine.journal.append(
        "unit-merged", story_key=task.story_key, branch=task.branch, target="main"
    )
    real_commit = verify.commit_paths

    def commit_fails(*args, **kwargs):
        raise verify.GitError("commit hook rejects tracked carry")

    monkeypatch.setattr(verify, "commit_paths", commit_fails)
    with pytest.raises(verify.GitError, match="commit hook"):
        engine._carry_harvested_deferrals(task)
    monkeypatch.setattr(verify, "commit_paths", real_commit)

    own_bytes = project.deferred_work.read_bytes()
    project.deferred_work.write_text(
        own_bytes.decode("utf-8") + f"\n{_OPERATOR_LEDGER_LINE}\n", encoding="utf-8"
    )
    edited = project.deferred_work.read_bytes()
    head = rev_parse_head(project.project)

    paused, _ = resume_engine(project, engine)
    with pytest.raises(RunPaused, match="Commit the whole ledger"):
        paused._replay_unlatched_ledger_carries()

    assert len(_rows(paused, "harvest-carry-foreign-dirt")) == 1
    assert _rows(paused, "harvest-carried") == []
    state = load_state(paused.run_dir).tasks[task.story_key]
    assert state.isolated_ledger_carried is False
    assert state.harvest_carry_commit_pending is True
    assert rev_parse_head(project.project) == head
    assert project.deferred_work.read_bytes() == edited

    project.deferred_work.write_bytes(own_bytes)
    resumed, _ = resume_engine(project, paused)
    resumed._replay_unlatched_ledger_carries()

    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert restored.isolated_ledger_carried is True
    assert restored.harvest_carry_commit_pending is False
    added = _carry_commit_adds(project)
    assert f"### DW-1: {_HARVEST_CARRY['summary']}" in added
    assert not any(_OPERATOR_LEDGER_LINE in line for line in added)
    assert worktree_clean(project.project)


def _ordinary_unit_with_a_bare_merged_row(project, *, commit_sha):
    """A DONE ordinary unit (no `dw_ids`) whose harvest carry is still owed, its
    worktree gone, and a bare `unit-merged` row in the journal — the shape a crash
    after teardown leaves, and the shape a row appended without a merge leaves."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(engine.run_dir / "worktrees" / "1-1-a"),
        commit_sha=commit_sha(project) if callable(commit_sha) else commit_sha,
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine.journal.append(
        "unit-merged", story_key=task.story_key, branch=task.branch, target="main"
    )
    engine._save()
    return engine, task


def test_ordinary_merged_row_without_target_evidence_pauses_the_replay(project):
    """The `unit-merged` row is the session's to append, so for an ordinary story
    it never stands for the merge alone: with the source consumed and the unit's
    commit absent from the target, the replay pauses naming the reason and carries
    nothing."""
    from bmad_loop.engine import RunPaused

    def off_target_commit(project):
        sha = git(project.project, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "elsewhere")
        git(project.project, "branch", "throwaway", sha)
        return sha

    engine, task = _ordinary_unit_with_a_bare_merged_row(project, commit_sha=off_target_commit)
    head = rev_parse_head(project.project)

    resumed, _ = resume_engine(project, engine)
    with pytest.raises(RunPaused, match="1-1-a"):
        resumed._replay_unlatched_ledger_carries()

    (row,) = _rows(resumed, "unit-merged-unverified")
    assert row["reason"] == "not-in-target"
    assert row["commit_sha"] == task.commit_sha and row["head"] == head
    assert "resume-ledger-carry" not in journal_kinds(resumed)
    assert "resume-unit-merge" not in journal_kinds(resumed)
    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert restored.isolated_ledger_carried is False
    assert _main_harvest_entries(project) == []
    assert rev_parse_head(project.project) == head


def test_ordinary_merged_row_with_no_commit_sha_pauses(project):
    """A consumed source with no recorded commit has nothing the target could
    hold: the replay pauses with `no-commit` rather than carry on the row."""
    from bmad_loop.engine import RunPaused

    engine, task = _ordinary_unit_with_a_bare_merged_row(project, commit_sha=None)

    resumed, _ = resume_engine(project, engine)
    with pytest.raises(RunPaused, match="1-1-a"):
        resumed._replay_unlatched_ledger_carries()

    (row,) = _rows(resumed, "unit-merged-unverified")
    assert row["reason"] == "no-commit" and row["head"] is None
    assert "resume-ledger-carry" not in journal_kinds(resumed)
    assert load_state(resumed.run_dir).tasks[task.story_key].isolated_ledger_carried is False


def test_ordinary_merged_row_with_consumed_source_carries_without_a_merge(project):
    """With the source consumed and the unit's commit in the target, the target
    holds the merge: the replay carries with no merge in front of it and no pause."""
    engine, task = _ordinary_unit_with_a_bare_merged_row(
        project, commit_sha=lambda project: rev_parse_head(project.project)
    )
    started = journal_kinds(engine).count("unit-merge-started")

    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()

    kinds = journal_kinds(resumed)
    assert "unit-merged-unverified" not in kinds
    assert "resume-unit-merge" not in kinds
    assert kinds.count("unit-merge-started") == started
    assert "resume-ledger-carry" in kinds
    assert load_state(resumed.run_dir).tasks[task.story_key].isolated_ledger_carried is True
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]


def test_ordinary_merged_row_with_a_leftover_unregistered_dir_reads_the_target(project):
    """A directory git no longer registers is no mount (a degraded teardown can
    leave one): the replay reads the target, as for a consumed source, rather
    than replay into `_reopen_unit`, which escalates an unregistered path.

    Ablation: probe `_source_mounted` with `is_dir()` alone and the replay
    escalates on the unregistered worktree."""
    engine, task = _ordinary_unit_with_a_bare_merged_row(
        project, commit_sha=lambda project: rev_parse_head(project.project)
    )
    leftover = Path(task.worktree_path)
    leftover.mkdir(parents=True)
    assert not verify.worktree_is_registered(project.project, leftover)

    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()

    kinds = journal_kinds(resumed)
    assert "resume-unit-merge" not in kinds
    assert "unit-merged-unverified" not in kinds
    assert "resume-ledger-carry" in kinds
    assert load_state(resumed.run_dir).tasks[task.story_key].isolated_ledger_carried is True


def test_ordinary_merged_row_with_a_mounted_source_replays_the_merge(project, monkeypatch):
    """While the unit's worktree is still mounted and registered, the replay re-runs
    the merge rather than read the row: a no-op over the landed branch that
    re-records `unit-merged` before the carry."""
    import bmad_loop.workspace as workspace_mod

    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, deferred=[_HARVEST_CARRY])],
    )
    real_remove = verify.worktree_remove
    real_rmtree = workspace_mod._rmtree_confined

    def teardown_fails(*args, **kwargs):
        raise verify.GitError("worktree teardown blocked")

    def crash_before_carry(_task) -> None:
        raise RuntimeError("host died after degraded teardown")

    monkeypatch.setattr(verify, "worktree_remove", teardown_fails)
    monkeypatch.setattr(workspace_mod, "_rmtree_confined", lambda *a, **k: True)
    engine._carry_isolated_ledger_writes = crash_before_carry
    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert Path(crashed.worktree_path).is_dir()
    assert verify.worktree_is_registered(project.project, Path(crashed.worktree_path))
    merged_rows = journal_kinds(engine).count("unit-merged")
    assert merged_rows == 1

    monkeypatch.setattr(verify, "worktree_remove", real_remove)
    monkeypatch.setattr(workspace_mod, "_rmtree_confined", real_rmtree)
    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()

    kinds = journal_kinds(resumed)
    assert "resume-unit-merge" in kinds
    assert kinds.count("unit-merged") == merged_rows + 1
    assert "unit-merged-unverified" not in kinds
    assert kinds.index("resume-unit-merge") < kinds.index("resume-ledger-carry")
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried is True


def _merged_unit_crashed_before_append(project, monkeypatch):
    """A merged unit whose terminal carry saved the latch and then lost the host
    BEFORE `append_entries` wrote anything: a tracked ledger still at HEAD, no row
    on disk, the latch set (DW-413)."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    # A consumed source: no worktree on disk, and the target holds the unit.
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        commit_sha=rev_parse_head(project.project),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine.journal.append(
        "unit-merged", story_key=task.story_key, branch=task.branch, target="main"
    )
    real_append = deferredwork.append_entries

    def host_dies_before_append(*args, **kwargs):
        raise SystemExit("host died before ledger append")

    monkeypatch.setattr(deferredwork, "append_entries", host_dies_before_append)
    with pytest.raises(SystemExit, match="host died"):
        engine._carry_harvested_deferrals(task)
    monkeypatch.setattr(deferredwork, "append_entries", real_append)

    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending
    assert _main_harvest_entries(project) == []
    assert worktree_clean(project.project)
    return engine, task


def test_harvest_carry_replay_after_a_pre_append_crash_pauses_over_an_operator_edit(
    project, monkeypatch
):
    """DW-413: a replay after a crash between the latch save and the append appends
    the rows again, so `carried` is non-empty — and it is still proved, because the
    latch was set before this pass. The operator's edit made while the run was down
    is neither committed nor modified; the run pauses with the latch kept. Once the
    operator commits their own edit, the next replay commits only the harvested row."""
    from bmad_loop.engine import RunPaused

    engine, task = _merged_unit_crashed_before_append(project, monkeypatch)
    operator_text = f"# Deferred Work\n\n{_OPERATOR_LEDGER_LINE}\n"
    project.deferred_work.write_text(operator_text, encoding="utf-8")
    head = rev_parse_head(project.project)

    paused, _ = resume_engine(project, engine)
    with pytest.raises(RunPaused, match="Commit the whole ledger"):
        paused._replay_unlatched_ledger_carries()

    (dirt,) = _rows(paused, "harvest-carry-foreign-dirt")
    assert "error" not in dirt  # real dirt, not a probe fault
    assert _rows(paused, "harvest-carried") == []
    assert rev_parse_head(project.project) == head
    on_disk = project.deferred_work.read_text(encoding="utf-8")
    assert _OPERATOR_LEDGER_LINE in on_disk  # the operator's line is untouched
    assert _HARVEST_CARRY["summary"] in on_disk  # this pass's re-append, uncommitted
    state = load_state(paused.run_dir).tasks[task.story_key]
    assert state.harvest_carry_commit_pending is True
    assert state.isolated_ledger_carried is False

    # The operator commits only their own edit; the carried row stays on disk.
    carried_bytes = project.deferred_work.read_bytes()
    project.deferred_work.write_text(operator_text, encoding="utf-8")
    git(project.project, "add", "--", str(project.deferred_work))
    git(project.project, "commit", "-q", "-m", "operator commits their note")
    project.deferred_work.write_bytes(carried_bytes)

    resumed, _ = resume_engine(project, paused)
    resumed._replay_unlatched_ledger_carries()

    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert restored.isolated_ledger_carried is True
    assert restored.harvest_carry_commit_pending is False
    added = _carry_commit_adds(project)
    assert f"### DW-1: {_HARVEST_CARRY['summary']}" in added
    assert not any(_OPERATOR_LEDGER_LINE in line for line in added)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert worktree_clean(project.project)


def test_harvest_carry_replay_after_a_pre_append_crash_commits_its_own_rows(project, monkeypatch):
    """DW-413: with no operator edit, the re-appending replay's own append over HEAD
    is exactly what the proof recomputes, so it commits the row it carried and clears
    the latch without a pause."""
    engine, task = _merged_unit_crashed_before_append(project, monkeypatch)
    head = rev_parse_head(project.project)

    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()

    assert _rows(resumed, "harvest-carry-foreign-dirt") == []
    assert [event["dw_ids"] for event in _rows(resumed, "harvest-carried")] == [["DW-1"]]
    restored = load_state(resumed.run_dir).tasks[task.story_key]
    assert restored.isolated_ledger_carried is True
    assert restored.harvest_carry_commit_pending is False
    assert rev_parse_head(project.project) != head
    assert f"### DW-1: {_HARVEST_CARRY['summary']}" in _carry_commit_adds(project)
    assert worktree_clean(project.project)


def test_fresh_harvest_carry_first_pass_commits_unproved(project):
    """The decided DW-413 boundary: only a pass whose latch was set BEFORE it began
    is proved. A fresh first pass that appends rows still commits the whole
    working-tree ledger — an uncommitted edit already in it included — with no
    pause, exactly as before DW-355."""
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    project.deferred_work.write_text(
        f"# Deferred Work\n\n{_OPERATOR_LEDGER_LINE}\n", encoding="utf-8"
    )
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine._save()

    engine._carry_harvested_deferrals(task)

    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert [event["dw_ids"] for event in _rows(engine, "harvest-carried")] == [["DW-1"]]
    added = _carry_commit_adds(project)
    assert f"### DW-1: {_HARVEST_CARRY['summary']}" in added
    assert _OPERATOR_LEDGER_LINE in added
    assert worktree_clean(project.project)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False


def test_harvest_carry_replay_pauses_over_a_staged_operator_ledger_edit(project):
    """DW-355: the index is proved too. A staged operator edit distinct from HEAD and
    from the intended ledger, with the working tree restored to exactly the carry's
    own bytes, would be destroyed by the commit's `git add`; the replay pauses and
    leaves the index as the operator staged it."""
    from bmad_loop.engine import RunPaused

    engine, task = _latched_own_carry(project)
    own_bytes = project.deferred_work.read_bytes()
    project.deferred_work.write_text(
        own_bytes.decode("utf-8") + f"\n{_OPERATOR_LEDGER_LINE}\n", encoding="utf-8"
    )
    git(project.project, "add", "--", str(project.deferred_work))
    project.deferred_work.write_bytes(own_bytes)
    staged = _index_entry(project)
    head = rev_parse_head(project.project)

    with pytest.raises(RunPaused, match="Commit the whole ledger"):
        engine._carry_harvested_deferrals(task)

    assert _index_entry(project) == staged
    assert project.deferred_work.read_bytes() == own_bytes
    assert rev_parse_head(project.project) == head
    assert len(_rows(engine, "harvest-carry-foreign-dirt")) == 1
    assert _rows(engine, "harvest-carried") == []
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending


def test_harvest_carry_replay_accepts_a_ledger_the_operator_committed(project):
    """DW-355: an operator who committed the whole ledger, carried rows included,
    leaves HEAD already holding them. The intended ledger is then HEAD itself, the
    proof passes, the commit is a no-op, and the latch clears without a pause."""
    engine, task = _latched_own_carry(project)
    git(project.project, "add", "--", str(project.deferred_work))
    git(project.project, "commit", "-q", "-m", "operator commits the ledger")
    head = rev_parse_head(project.project)

    engine._carry_harvested_deferrals(task)

    assert rev_parse_head(project.project) == head
    assert worktree_clean(project.project)
    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert [event["dw_ids"] for event in _rows(engine, "harvest-carried")] == [[]]
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False


def test_harvest_carry_replay_commits_a_ledger_the_operator_staged(project):
    """DW-355: an operator who only `git add`s the ledger after the rejected commit
    stages exactly the carry's own bytes. An index holding the intended ledger is
    the write itself, not foreign content, so the replay commits the row and clears
    the latch without a pause."""
    engine, task = _latched_own_carry(project)
    git(project.project, "add", "--", str(project.deferred_work))
    head = rev_parse_head(project.project)

    engine._carry_harvested_deferrals(task)

    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert rev_parse_head(project.project) != head
    assert "carry harvested findings from 1-1-a" in git(project.project, "log", "-1", "--format=%s")
    assert worktree_clean(project.project)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False


def test_harvest_carry_replay_accepts_a_crlf_ledger_the_operator_committed(project):
    """DW-355: when HEAD already holds every row the intended ledger is HEAD's RAW
    blob, so a ledger committed CRLF (a Windows host without `core.autocrlf`) and
    checked out unchanged on an LF host still proves clean. Re-encoding the fold with
    `os.linesep` there would hash LF bytes against a CRLF blob and pause every resume
    over a pristine tree."""
    engine, task = _latched_own_carry(project)
    crlf = project.deferred_work.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    project.deferred_work.write_bytes(crlf)
    # `autocrlf=false` for this commit only: set on the repo, it would turn every
    # file Git-for-Windows' system `autocrlf=true` checked out CRLF into a
    # modification and fail the clean-tree assertion below. Git never
    # re-normalizes a path whose index blob already holds CRLF, so the ledger
    # itself stays clean under either setting.
    git(project.project, "-c", "core.autocrlf=false", "add", "--", str(project.deferred_work))
    git(
        project.project,
        "-c",
        "core.autocrlf=false",
        "commit",
        "-q",
        "-m",
        "operator commits a CRLF ledger",
    )
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert verify.file_bytes_at_revision(project.project, "HEAD", rel) == crlf
    head = rev_parse_head(project.project)

    engine._carry_harvested_deferrals(task)

    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert rev_parse_head(project.project) == head
    assert project.deferred_work.read_bytes() == crlf
    assert worktree_clean(project.project)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False


def test_harvest_carry_replay_pauses_when_the_ownership_probe_faults(project, monkeypatch):
    """DW-355: the proof fails CLOSED. A HEAD blob it cannot read is not "the ledger
    is mine", so the latch-only replay pauses rather than committing unproved."""
    from bmad_loop.engine import RunPaused

    engine, task = _latched_own_carry(project)
    head = rev_parse_head(project.project)

    def blob_read_fails(*args, **kwargs):
        raise verify.GitError("cat-file fails")

    monkeypatch.setattr(verify, "file_bytes_at_revision", blob_read_fails)

    with pytest.raises(RunPaused, match="could not verify.*cat-file fails"):
        engine._carry_harvested_deferrals(task)

    assert rev_parse_head(project.project) == head
    (dirt,) = _rows(engine, "harvest-carry-foreign-dirt")
    assert dirt["error"] == "GitError: cat-file fails"
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending


def test_harvest_carry_foreign_dirt_pause_folds_a_multiline_probe_error(project):
    """DW-417: the probe-fault notice folds `{error}` into one segment of its line,
    so a multi-line, control-bearing fault text cannot land in ATTENTION as loose
    lines; the `harvest-carry-foreign-dirt` row keeps it raw.

    Ablation: interpolate the raw `error` in the notice and a loose `hint: y` line
    lands in ATTENTION."""
    from bmad_loop.engine import RunPaused

    engine, _ = make_engine(project, [])
    engine.run_dir.mkdir(parents=True, exist_ok=True)
    task = StoryTask(story_key="1-1-a", epic=1)
    engine.state.tasks[task.story_key] = task
    error = "GitError: fatal: x\x1b[31m\nhint: y"

    with pytest.raises(RunPaused):
        engine._pause_for_harvest_carry_foreign_dirt(task, project.deferred_work, error=error)

    lines = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8").splitlines()
    assert lines and lines[0].startswith("[")
    assert not any(line.lstrip().startswith("hint: y") for line in lines)
    assert any("GitError: fatal: x\\x1b[31m ⏎ hint: y" in line for line in lines)
    assert "\x1b" not in "\n".join(lines)
    (dirt,) = _rows(engine, "harvest-carry-foreign-dirt")
    assert dirt["error"] == error


def test_harvest_carry_replay_commits_an_untracked_ledger_unproved(project):
    """DW-355's #460 boundary: a ledger HEAD does not carry has no baseline to prove
    against, so a latch-only replay commits it exactly as before — an extra line
    included — rather than pausing."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    _append_own_row(project.deferred_work)
    with project.deferred_work.open("a", encoding="utf-8") as fh:
        fh.write(f"\n{_OPERATOR_LEDGER_LINE}\n")
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert rel in verify.untracked_files(project.project)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
        harvest_carry_commit_pending=True,
    )
    engine.state.tasks[task.story_key] = task
    engine._save()
    head = rev_parse_head(project.project)

    engine._carry_harvested_deferrals(task)

    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert [event["dw_ids"] for event in _rows(engine, "harvest-carried")] == [[]]
    assert rev_parse_head(project.project) != head
    assert "carry harvested findings from 1-1-a" in git(project.project, "log", "-1", "--format=%s")
    assert verify.path_tracked(project.project, rel)
    assert worktree_clean(project.project)
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False


def test_harvest_carry_replay_leaves_an_external_ledger_unproved(project, tmp_path):
    """DW-355: a ledger outside the repo is no git operand to prove, so a latch-only
    replay takes the existing `may_degrade` path and clears the latch, no pause."""
    external_paths = ProjectPaths(
        project=project.project,
        implementation_artifacts=tmp_path / "external-artifacts",
        planning_artifacts=project.planning_artifacts,
        output_folder=project.output_folder,
        repo_root=project.repo_root,
    )
    engine, _ = make_engine(external_paths, [])
    _append_own_row(external_paths.deferred_work)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[_harvest_record()],
        harvest_carry_commit_pending=True,
    )
    engine.state.tasks[task.story_key] = task
    engine._save()
    head = rev_parse_head(project.project)

    engine._carry_harvested_deferrals(task)

    assert _rows(engine, "harvest-carry-foreign-dirt") == []
    assert [event["dw_ids"] for event in _rows(engine, "harvest-carried")] == [[]]
    assert rev_parse_head(project.project) == head
    assert load_state(engine.run_dir).tasks[task.story_key].harvest_carry_commit_pending is False
    assert [entry.title for entry in _main_harvest_entries(external_paths)] == [
        _HARVEST_CARRY["summary"]
    ]


def test_unmerged_terminal_unit_does_not_replay_harvest_carry(project):
    """A terminal phase and live directory alone are not durable merge evidence."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    worktree.mkdir(parents=True)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task

    engine._replay_unlatched_ledger_carries()

    assert not project.deferred_work.exists()
    assert task.isolated_ledger_carried is False
    assert "resume-ledger-carry" not in journal_kinds(engine)


def test_started_merge_replay_failure_does_not_carry_harvest(project, monkeypatch):
    """Write-ahead merge intent cannot stand in for successful merge proof."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    source = rev_parse_head(unit.path)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(unit.path),
        branch=unit.branch,
        baseline_commit=unit.baseline,
        commit_sha=source,
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    engine.journal.append(
        "unit-merge-started",
        story_key=task.story_key,
        branch=task.branch,
        target="main",
        strategy="merge",
        source=source,
    )

    def replay_fails(*args, **kwargs):
        raise verify.GitError("replayed merge still conflicts")

    monkeypatch.setattr(engine, "_merge_local", replay_fails)

    with pytest.raises(verify.GitError, match="still conflicts"):
        engine._replay_unlatched_ledger_carries()

    assert not project.deferred_work.exists()
    assert task.isolated_ledger_carried is False
    assert "resume-unit-merge" in journal_kinds(engine)
    assert "resume-ledger-carry" not in journal_kinds(engine)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("story_key", "1-2-other"),
        ("branch", "bmad-loop/test-run/other-branch"),
        ("target", "release"),
    ],
)
def test_mismatched_unit_merge_evidence_does_not_replay_harvest_carry(project, field, value):
    """Replay requires the merged story, unit branch, and target to all match."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    worktree.mkdir(parents=True)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
    )
    engine.state.tasks[task.story_key] = task
    evidence = {
        "story_key": task.story_key,
        "branch": task.branch,
        "target": "main",
    }
    evidence[field] = value
    engine.journal.append("unit-merged", **evidence)

    engine._replay_unlatched_ledger_carries()

    assert not project.deferred_work.exists()
    assert task.isolated_ledger_carried is False
    assert "resume-ledger-carry" not in journal_kinds(engine)


def test_done_isolated_unit_dedupes_a_tracked_closed_harvest_after_merge(project):
    from bmad_loop import deferredwork

    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head_before = rev_parse_head(project.project)

    def close_harvest_then_review(spec):
        wt = project.rebased(spec.cwd)
        assert deferredwork.mark_done(
            wt.deferred_work,
            "DW-1",
            "2026-08-03",
            "fixed before the unit merged",
        )
        return wt_review_effect(project, "1-1-a", clean=True)(spec)

    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY]),
            close_harvest_then_review,
        ],
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    entries = _main_harvest_entries(project)
    assert len(entries) == 1 and entries[0].title == _HARVEST_CARRY["summary"]
    assert not entries[0].open
    assert [event["dw_ids"] for event in _harvest_carry_events(engine)] == [[]]
    subjects = git(project.project, "log", "--format=%s", f"{head_before}..HEAD").splitlines()
    assert not [
        subject
        for subject in subjects
        if subject.startswith("chore(deferred-work): carry harvested findings")
    ]


def test_awaiting_operator_isolated_unit_carries_a_gitignored_harvest(project):
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                final_status="awaiting-operator",
                followup_review=False,
                operator_actions=["publish the DNS record"],
                deferred=[_HARVEST_CARRY],
            )
        ],
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.awaiting_operator == 1 and task.phase == Phase.AWAITING_OPERATOR
    assert task.isolated_ledger_carried
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert [event["dw_ids"] for event in _harvest_carry_events(engine)] == [["DW-1"]]


@pytest.mark.parametrize(
    ("merge_strategy", "resumed_strategy"),
    [("merge", "ff"), ("ff", "squash"), ("squash", "merge")],
)
def test_host_loss_after_merge_before_evidence_replays_gitignored_harvest(
    project, monkeypatch, merge_strategy, resumed_strategy
):
    """Replay uses durable merge intent even when the live policy changed. The
    merge landed before the crash (the target already advanced to the recorded
    integration candidate), so the replay detects the landed candidate and runs NO
    git merge and no collision cleanup — it only re-records and carries.

    Ablation: delete the `_candidate_landed` short-circuit in `merge_local` and
    `replay_merge_refs == []` FAILS (the replay recomposes)."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
        policy=wt_policy(merge_strategy=merge_strategy),
    )
    real_append = engine.journal.append

    def host_dies_before_merge_evidence(kind, **fields):
        if kind == "unit-merged":
            raise SystemExit("host died before merge evidence")
        return real_append(kind, **fields)

    monkeypatch.setattr(engine.journal, "append", host_dies_before_merge_evidence)
    with pytest.raises(SystemExit, match="host died before merge evidence"):
        engine.run()

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    landed_head = rev_parse_head(project.project)
    assert crashed.phase == Phase.BUILT and not crashed.isolated_ledger_carried
    assert crashed.dw_ids == [] and crashed.integration_attempt is None
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert Path(crashed.worktree_path).is_dir()
    assert not project.deferred_work.exists()
    assert "unit-merged" not in journal_kinds(engine)

    # no `append` restore: the resumed engine reopens its own `Journal` (DW-241)
    replay_collision_refs: list[str] = []
    replay_protected: list[object] = []
    replay_merge_refs: list[str] = []
    replay_strategies: list[str] = []
    real_clean = verify.clean_incoming_collisions
    real_merge = verify.merge_branch

    def record_collision_ref(repo, target, merge_ref, **kwargs):
        replay_collision_refs.append(merge_ref)
        # forward the keywords rather than dropping them: dropping `on_tolerated`
        # would silently disable the journal event on the replay path (#460), and
        # dropping `protected` would silently disable the carry-path guard there
        # (#618). Recorded, not just forwarded, so the assertion below catches both
        # a stub that swallows the keyword and a call site that stops passing it.
        replay_protected.append(kwargs.get("protected"))
        return real_clean(repo, target, merge_ref, **kwargs)

    def record_merge_ref(repo, merge_ref, **kwargs):
        replay_merge_refs.append(merge_ref)
        replay_strategies.append(kwargs["strategy"])
        return real_merge(repo, merge_ref, **kwargs)

    monkeypatch.setattr(verify, "clean_incoming_collisions", record_collision_ref)
    monkeypatch.setattr(verify, "merge_branch", record_merge_ref)
    resumed, _ = resume_engine(project, engine, policy=wt_policy(merge_strategy=resumed_strategy))
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert resumed.state.tasks["1-1-a"].integration_attempt is None
    assert rev_parse_head(project.project) == landed_head
    assert crashed.integration_candidate is not None
    assert crashed.integration_candidate["candidate_sha"] == landed_head
    # the landed candidate short-circuits the replay: no git merge, no cleanup
    # (the #618 `protected` wiring is pinned by the recompose test below)
    assert replay_collision_refs == [] and replay_protected == []
    assert replay_merge_refs == [] and replay_strategies == []
    assert "unit-merge-started" in journal_kinds(resumed)
    assert "unit-merged" in journal_kinds(resumed)
    assert [
        (entry["strategy"], entry["source"])
        for entry in resumed.journal.entries()
        if entry["kind"] == "resume-unit-merge"
    ] == [(merge_strategy, crashed.commit_sha)]
    assert [
        (entry["strategy"], entry["source"])
        for entry in resumed.journal.entries()
        if entry["kind"] == "unit-merged"
    ] == [(merge_strategy, crashed.commit_sha)]
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


@pytest.mark.parametrize(
    ("merge_strategy", "resumed_strategy"),
    [("merge", "ff"), ("ff", "squash"), ("squash", "merge")],
)
def test_host_loss_before_candidate_advance_recomposes_with_the_durable_strategy(
    project, monkeypatch, merge_strategy, resumed_strategy
):
    """The host dies after the candidate was composed and `unit-merge-started` was
    journaled, but before the target advanced. The resumed run finds the recorded
    candidate NOT on the target, so it recomposes with the DURABLE strategy (not the
    live policy's), advances by `ff`, and the story lands."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
        policy=wt_policy(merge_strategy=merge_strategy),
    )
    pre_run_head = rev_parse_head(project.project)
    real_merge = verify.merge_branch
    main = project.project.resolve()

    def host_dies_at_the_advance(repo, merge_ref, **kwargs):
        if Path(repo).resolve() == main:
            raise SystemExit("host died before the target advanced")
        return real_merge(repo, merge_ref, **kwargs)

    monkeypatch.setattr(verify, "merge_branch", host_dies_at_the_advance)
    with pytest.raises(SystemExit, match="host died before the target advanced"):
        engine.run()

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.BUILT and crashed.integration_candidate is not None
    assert rev_parse_head(project.project) == pre_run_head  # nothing landed
    assert "unit-merge-started" in journal_kinds(engine)
    assert "candidate-advanced" not in journal_kinds(engine)

    replay_collision_refs: list[str] = []
    replay_protected: list[object] = []
    merges: list[tuple[bool, str]] = []  # (main checkout?, strategy)
    real_clean = verify.clean_incoming_collisions

    def record_collision_ref(repo, target, merge_ref, **kwargs):
        # forwarded AND recorded: dropping `protected` would silently disable the
        # carry-path guard on the replay route (#618)
        replay_collision_refs.append(merge_ref)
        replay_protected.append(kwargs.get("protected"))
        return real_clean(repo, target, merge_ref, **kwargs)

    def record_merge(repo, merge_ref, **kwargs):
        merges.append((Path(repo).resolve() == main, kwargs["strategy"]))
        return real_merge(repo, merge_ref, **kwargs)

    monkeypatch.setattr(verify, "clean_incoming_collisions", record_collision_ref)
    monkeypatch.setattr(verify, "merge_branch", record_merge)
    resumed, _ = resume_engine(project, engine, policy=wt_policy(merge_strategy=resumed_strategy))
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    task = resumed.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    candidate_sha = task.integration_candidate["candidate_sha"]
    assert merges == [(False, merge_strategy), (True, "ff")]
    assert replay_collision_refs == [candidate_sha]
    # The replay reaches `merge_local` by its own route, so the carry-path guard has
    # to be wired inside it rather than at the live-run caller. Pinned as the exact
    # tuple: a `protected=()` that reached here would satisfy "was passed" while
    # guarding nothing. The board alone, not the ledger — this row gitignores the
    # ledger, and an artifact git does not track has no committed baseline for the
    # carry to diverge from, so the wiring omits it (`_carried_artifact_rels`).
    assert replay_protected == [(project.sprint_status.relative_to(project.project).as_posix(),)]
    assert verify.is_ancestor(project.project, candidate_sha, rev_parse_head(project.project))
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [
        (entry["strategy"], entry["source"])
        for entry in resumed.journal.entries()
        if entry["kind"] == "unit-merged"
    ] == [(merge_strategy, crashed.commit_sha)]
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert not candidate_worktree_path(resumed.run_dir, "1-1-a").exists()


@pytest.mark.parametrize("merge_strategy", ["merge", "ff", "squash"])
def test_merge_replay_rejects_a_unit_branch_advanced_after_recorded_source(
    project, monkeypatch, merge_strategy
):
    """Recovery preserves and refuses commits outside the completed session."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
        policy=wt_policy(merge_strategy=merge_strategy),
    )
    real_append = engine.journal.append

    def host_dies_before_merge_evidence(kind, **fields):
        if kind == "unit-merged":
            raise SystemExit("host died before merge evidence")
        return real_append(kind, **fields)

    monkeypatch.setattr(engine.journal, "append", host_dies_before_merge_evidence)
    with pytest.raises(SystemExit, match="host died before merge evidence"):
        engine.run()

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    landed_head = rev_parse_head(project.project)
    unit_path = Path(crashed.worktree_path)
    (unit_path / "late.txt").write_text("not part of the completed session\n", encoding="utf-8")
    git(unit_path, "add", "late.txt")
    git(unit_path, "commit", "-q", "-m", "late unverified commit")
    advanced_head = rev_parse_head(unit_path)
    assert advanced_head != crashed.commit_sha

    # no `append` restore: the resumed engine reopens its own `Journal` (DW-241)
    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert rev_parse_head(project.project) == landed_head
    assert not (project.project / "late.txt").exists()
    assert unit_path.is_dir()
    assert branch_exists(project.project, crashed.branch)
    assert rev_parse_head(unit_path) == advanced_head
    assert "unit-merged" not in journal_kinds(resumed)
    assert not project.deferred_work.exists()
    restored = load_state(resumed.run_dir).tasks["1-1-a"]
    assert restored.phase == Phase.ESCALATED
    assert not restored.isolated_ledger_carried


def test_crashed_post_merge_harvest_carry_replays_and_persists_its_latch(project):
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
    )

    def crash_before_carry(_task) -> None:
        raise RuntimeError("host died after merge and teardown")

    # The WorktreeFlow callback must look this method up when invoked, not capture
    # the original bound method at Engine construction time.
    engine._carry_isolated_ledger_writes = crash_before_carry
    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    assert crashed.harvested_deferrals
    assert not Path(crashed.worktree_path).exists()
    assert not project.deferred_work.exists()

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert adapter.sessions == []
    assert "resume-ledger-carry" in journal_kinds(resumed)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


def test_crashed_post_merge_harvest_carry_replays_when_teardown_leaves_directory(
    project, monkeypatch
):
    """A stale teardown directory is not evidence that the merge never landed."""
    import bmad_loop.workspace as workspace_mod

    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                followup_review=False,
                deferred=[_HARVEST_CARRY],
            )
        ],
    )
    real_remove = verify.worktree_remove
    real_rmtree = workspace_mod._rmtree_confined

    def teardown_fails(*args, **kwargs):
        raise verify.GitError("worktree teardown blocked")

    def leave_directory(*args, **kwargs):
        return True

    def crash_before_carry(_task) -> None:
        raise RuntimeError("host died after degraded teardown")

    monkeypatch.setattr(verify, "worktree_remove", teardown_fails)
    monkeypatch.setattr(workspace_mod, "_rmtree_confined", leave_directory)
    engine._carry_isolated_ledger_writes = crash_before_carry
    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    assert Path(crashed.worktree_path).is_dir()
    assert "unit-merged" in journal_kinds(engine)
    assert "worktree-teardown-degraded" in journal_kinds(engine)
    assert not project.deferred_work.exists()

    monkeypatch.setattr(verify, "worktree_remove", real_remove)
    monkeypatch.setattr(workspace_mod, "_rmtree_confined", real_rmtree)
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert adapter.sessions == []
    assert "resume-ledger-carry" in journal_kinds(resumed)
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


def test_worktree_defer_then_next_story_succeeds(project):
    """A deferred (kept) unit must not block the next story's worktree/merge."""
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    script = _defer_script(project, "1-1-a") + [
        wt_dev_effect(project, "1-2-b"),
        wt_review_effect(project, "1-2-b", clean=True),
    ]
    engine, _ = make_engine(project, script, policy=wt_policy(limits=_NO_DAMP))
    summary = engine.run()

    assert summary.deferred == 1 and summary.done == 1
    assert "change for 1-2-b" in (project.project / "src.txt").read_text()
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()


def test_branch_per_run_kept_failure_detaches_so_next_unit_runs(project):
    """branch_per=run shares one branch; keeping a kept-failed unit's worktree
    checked out on it would block every later unit's mount and cascade the whole
    run into never-attempted deferrals. close_unit_workspace detaches the kept
    worktree's HEAD, freeing the shared branch so the next unit gets a genuine
    attempt instead of insta-deferring on a collision (issue #138)."""
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    script = _defer_script(project, "1-1-a") + [
        wt_dev_effect(project, "1-2-b"),
        wt_review_effect(project, "1-2-b", clean=True),
    ]
    engine, _ = make_engine(project, script, policy=wt_policy(branch_per="run", limits=_NO_DAMP))
    summary = engine.run()

    # 1-1-a defers (kept), but 1-2-b actually runs and lands — no collision cascade
    assert summary.deferred == 1 and summary.done == 1 and not summary.paused
    assert "worktree-open-failed" not in journal_kinds(engine)
    assert engine.state.tasks["1-2-b"].phase == Phase.DONE
    assert not engine.state.tasks["1-2-b"].defer_reason
    assert "change for 1-2-b" in (project.project / "src.txt").read_text()
    # the kept 1-1-a worktree is detached (freeing the shared run branch), while
    # the branch ref itself survives for inspection
    assert branch_exists(project.project, "bmad-loop/test-run")
    kept = [p for p in worktree_list(project.project) if p.resolve() != project.project.resolve()]
    assert len(kept) == 1 and current_branch(kept[0]) == "HEAD"


def test_worktree_followup_damped_commits_and_integrates(project):
    """Damping fires the same in worktree isolation (default cap 1, no _isolated
    guard): a finalized unit whose review keeps recommending a follow-up converges
    after one honored round and the work MERGES into the main repo. No ledger
    entry is filed anywhere — the spent budget is journal-only. Exempting
    isolation would leave isolated runs non-convergent AND deferred (strictly
    worse), which this locks out."""
    from bmad_loop import deferredwork

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    script = [wt_dev_effect(project, "1-1-a")] + [
        wt_review_effect(project, "1-1-a", clean=False) for _ in range(3)
    ]
    engine, _ = make_engine(project, script)  # default wt_policy() → cap 1
    summary = engine.run()

    assert summary.done == 1 and summary.deferred == 0 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DONE
    assert task.review_cycle == 2 and task.followup_reviews_spent == 1
    # the unit's work merged into the main repo (target branch checkout)
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    kinds = journal_kinds(engine)
    assert "review-followup-damped" in kinds and "unit-merged" in kinds
    assert "story-deferred" not in kinds
    # no refiled follow-up anywhere — the spent budget is journal-only
    ledger = (
        project.deferred_work.read_text(encoding="utf-8") if project.deferred_work.exists() else ""
    )
    assert not any(
        e.open and "origin: review-budget-followup" in e.body
        for e in deferredwork.parse_ledger(ledger)
    )


# The review-budget follow-up carry (#425) is retired with the ticket class it
# delivered: a spent review budget is journaled, never filed as a ledger entry,
# so an isolated merge has nothing to strand. One row locks that in on the
# gitignored shape — the one whose row NEEDED the retired carry.


def test_a_damped_isolated_story_journals_without_writing_any_ledger(project):
    """Gitignored ledger — the shape whose row needed the retired #425 carry. A
    damped force-converge journals the spent budget and writes NO ledger entry:
    not in the unit worktree, not in the main checkout, nothing to carry."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    script = [wt_dev_effect(project, "1-1-a")] + [
        wt_review_effect(project, "1-1-a", clean=False) for _ in range(3)
    ]
    engine, _ = make_engine(project, script)  # default wt_policy() → cap 1
    summary = engine.run()

    assert summary.done == 1 and summary.deferred == 0 and not summary.paused
    damped = [e for e in engine.journal.entries() if e["kind"] == "review-followup-damped"]
    assert len(damped) == 1 and damped[0]["re_review_capped"] is False
    assert "refiled" not in damped[0]
    assert not project.deferred_work.exists()  # no main-checkout row
    assert "review-followup-carried" not in journal_kinds(engine)


# ----------------------------------------------------------------- configured target


def test_configured_target_branch_created_and_checked_out(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(target_branch="integration"),
    )
    summary = engine.run()

    assert summary.done == 1
    assert engine.state.target_branch == "integration"
    assert current_branch(project.project) == "integration"
    assert branch_exists(project.project, "integration")
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_integration_waits_for_another_runs_lock_then_pauses_and_resume_merges(
    project, monkeypatch
):
    """Two runs over one repository serialize their merge-back. While another run
    holds the integration lock, this run's finished unit waits, then pauses past
    `[scm] integration_lock_timeout_min` with the work intact (task DONE, worktree
    mounted, nothing merged) and a reason naming the other run's integration, never
    a conflict. Once the lock is free, a plain resume merges with zero sessions.

    Ablation: remove `integrate_unit`'s `integration_guard` wrap and the first run
    merges straight through without pausing."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    monkeypatch.setattr(engine._worktree_flow, "_integration_lock_timeout_s", lambda: 0.2)

    with hold_integration_lock(project):
        summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.paused and not summary.crashed
    assert engine.state.paused_stage == PAUSE_ESCALATION
    reason = engine.state.paused_reason or ""
    assert "another run is integrating" in reason
    assert "conflict" not in reason.lower()
    assert task.phase == Phase.BUILT
    assert task.worktree_path and Path(task.worktree_path).is_dir()
    assert "unit-merged" not in journal_kinds(engine)
    (wait,) = _rows(engine, "integration-lock-wait")
    assert wait["story_key"] == "1-1-a" and wait["holder_unread"] == "no holder record"
    assert len(_rows(engine, "integration-lock-timeout")) == 1
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_merge_pauses_on_a_foreign_merge_and_leaves_it_intact(project, tmp_path):
    """A merge the run did not start — the operator's `git merge --no-commit` in the
    main checkout — pauses the merge-back before any hook or write-ahead record
    (`merge-target-mid-merge`), and that merge is left exactly as it was. Once the
    operator abandons it, a plain resume merges with zero sessions.

    Ablation: drop the `require_target_not_mid_merge` call in `merge_local` and the
    row is missing — `merge_branch`'s own refusal escalates the story instead."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    side = tmp_path / "side-wt"
    verify.worktree_add(project.project, side, "side", "main")
    (side / "side.txt").write_text("side\n")
    git(side, "add", "-A")
    git(side, "commit", "-q", "-m", "side work")
    side_sha = git(side, "rev-parse", "HEAD")
    verify.worktree_remove(project.project, side, force=True)
    dev = wt_dev_effect(project, "1-1-a", followup_review=False)

    def dev_then_operator_merge(spec):
        result = dev(spec)
        git(project.project, "merge", "--no-ff", "--no-commit", "side")
        return result

    engine, _ = make_engine(project, [dev_then_operator_merge])
    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.paused and not summary.crashed
    (row,) = _rows(engine, "merge-target-mid-merge")
    assert row["story_key"] == "1-1-a" and row["branch"] == task.branch
    assert git(project.project, "rev-parse", "MERGE_HEAD") == side_sha
    assert task.phase == Phase.BUILT
    assert "unit-merged" not in journal_kinds(engine)
    assert "did not start" in (engine.state.paused_reason or "")

    git(project.project, "merge", "--abort")
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert "unit-merged" in journal_kinds(resumed)
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_configured_target_checkout_waits_for_the_integration_lock(project, monkeypatch):
    """Creating and checking out a configured target writes the main checkout
    another run may be integrating into, so it holds the integration lock too: a
    run starting while the lock is held pauses before touching the target.

    Ablation: remove `ensure_target_branch`'s `integration_guard` wrap and the run
    creates and checks out the target, then pauses only at merge-back."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(target_branch="integration"),
    )
    monkeypatch.setattr(engine._worktree_flow, "_integration_lock_timeout_s", lambda: 0.2)

    with hold_integration_lock(project):
        summary = engine.run()

    assert summary.paused and not summary.crashed
    assert "another run is integrating" in (engine.state.paused_reason or "")
    assert not branch_exists(project.project, "integration")
    assert current_branch(project.project) == "main"
    assert adapter.sessions == []
    assert len(_rows(engine, "integration-lock-wait")) == 1


def test_hard_stop_while_waiting_for_the_integration_lock_stops_the_run(project, monkeypatch):
    """A hard `bmad-loop stop` that lands while this run waits for another run's
    integration lock stops the run then and there (`run-stop` via the control
    file, an `integration-lock-interrupted` row), with nothing merged and the
    unit intact: task DONE, worktree mounted. It does NOT sit out the wait — on
    Windows the control file is the only stop channel, and a wait that ignored it
    would outlast `stop`'s grace period and be force-killed. Once the lock is
    free, a plain resume merges with zero sessions.

    The request is lodged as `integration_guard` reads the wait's timeout, i.e.
    after the dev session's own stop checks, so only the lock's poll can see it;
    the 30s timeout is long enough that a loop not asking would time out and
    pause, never stop.

    Ablation, performed: drop the `if stop_pending():` arm from
    `integrationlock.integration_lock`'s contended poll and the run sits out the
    whole 30s, then pauses on `integration-lock-timeout` instead of stopping."""
    monkeypatch.setattr("bmad_loop.engine.kill_session", lambda rid: None)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    lodged: list[str] = []

    def stop_lands_as_the_wait_begins() -> float:
        # `runs.stop_run`'s control file, lodged the way it writes a hard request
        (engine.run_dir / runs.STOP_REQUEST_FILE).write_text(
            '{"requested_at": "2026-12-04T00:00:00", "mode": "hard"}', encoding="utf-8"
        )
        lodged.append("hard")
        return 30.0

    monkeypatch.setattr(
        engine._worktree_flow, "_integration_lock_timeout_s", stop_lands_as_the_wait_begins
    )

    with hold_integration_lock(project):
        summary = engine.run()

    assert lodged == ["hard"]  # premise: the only wait was the merge-back's
    saved = load_state(engine.run_dir)
    assert saved.stopped and not saved.finished and not summary.crashed
    assert not summary.paused and not saved.paused_reason
    (stop,) = _rows(engine, "run-stop")
    assert stop["via"] == "stop-request"
    (interrupted,) = _rows(engine, "integration-lock-interrupted")
    assert interrupted["story_key"] == "1-1-a"
    assert _rows(engine, "integration-lock-timeout") == []
    assert "stop-request-discarded" not in journal_kinds(engine)  # honored, not stale
    assert not (engine.run_dir / runs.STOP_REQUEST_FILE).exists()  # consumed
    task = saved.tasks["1-1-a"]
    assert task.phase == Phase.BUILT
    assert task.worktree_path and Path(task.worktree_path).is_dir()
    assert branch_exists(project.project, task.branch)
    assert "unit-merged" not in journal_kinds(engine)
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_landed_unit_carry_replay_pauses_while_the_main_checkout_is_off_its_target(
    project, monkeypatch
):
    """A unit whose merge LANDED before the host died replays only its ledger carry
    on resume — `_merge_local`, and with it the two target checks it opens with, is
    skipped. The carry still writes into the main checkout, so the replay asks
    `require_integration_target` itself: the operator checked out another branch
    meanwhile, so the resume pauses (`merge-target-not-checked-out`) with nothing
    written there and the latch still armed. Once the target is back, a plain
    resume carries it.

    Ablation, performed: drop the `require_integration_target` call at the top of
    `_replay_unlatched_ledger_carries`'s guarded body and the resume finishes
    (done, not paused) with the carry run against the checkout of `elsewhere`."""
    ignore_before_commit(project, "deferred-work.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, deferred=[_HARVEST_CARRY])],
    )

    def crash_before_carry(_task: StoryTask) -> None:
        raise RuntimeError("host died after merge and teardown")

    # an instance attribute: the WorktreeFlow callback looks the method up late
    monkeypatch.setattr(engine, "_carry_isolated_ledger_writes", crash_before_carry)
    assert engine.run().crashed
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and crashed.harvested_deferrals
    assert not crashed.isolated_ledger_carried
    assert "unit-merged" in journal_kinds(engine)  # premise: the merge already landed
    assert engine.state.target_branch == "main"

    git(project.project, "checkout", "-q", "-b", "elsewhere")
    elsewhere_head = rev_parse_head(project.project)

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.paused and not summary.crashed and adapter.sessions == []
    (row,) = _rows(resumed, "merge-target-not-checked-out")
    assert row["story_key"] == "1-1-a"
    assert row["target_branch"] == "main" and row["checked_out_branch"] == "elsewhere"
    assert "`git checkout main`" in (resumed.state.paused_reason or "")
    assert not project.deferred_work.exists()  # nothing carried into `elsewhere`
    assert current_branch(project.project) == "elsewhere"
    assert rev_parse_head(project.project) == elsewhere_head
    paused = load_state(resumed.run_dir).tasks["1-1-a"]
    assert paused.phase == Phase.DONE and paused.harvested_deferrals
    assert not paused.isolated_ledger_carried

    git(project.project, "checkout", "-q", "main")
    final, adapter = resume_engine(project, resumed)
    summary = final.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(final.run_dir).tasks["1-1-a"].isolated_ledger_carried


def test_deferred_carry_replay_pauses_on_a_foreign_merge_and_leaves_it_intact(project, tmp_path):
    """A DEFERRED unit whose harvest carry was owed when the host died replays that
    carry on resume, under the integration lock and outside `_merge_local`. The
    operator has a `git merge --no-commit` in progress in the main checkout, which
    the carry would write its ledger row into — so the replay asks
    `require_integration_target` first: it pauses with `merge-target-mid-merge`,
    the foreign merge exactly as it was, no ledger written and the commit intent
    still latched. Once the operator aborts that merge, the replay carries it.

    Ablation, performed: drop the `require_integration_target` call ahead of the
    deferred carry in `_replay_unlatched_ledger_carries` and no pause comes — the
    carry appends into the operator's half-done merge and its commit dies on
    git's `cannot do a partial commit during a merge` (`GitError`)."""
    from bmad_loop.engine import RunPaused

    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    side = tmp_path / "side-wt"
    verify.worktree_add(project.project, side, "side", "main")
    (side / "side.txt").write_text("side\n")
    git(side, "add", "-A")
    git(side, "commit", "-q", "-m", "side work")
    side_sha = git(side, "rev-parse", "HEAD")
    verify.worktree_remove(project.project, side, force=True)

    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DEFERRED,
        worktree_path=str(engine.run_dir / "worktrees" / "1-1-a"),
        commit_sha=rev_parse_head(project.project),
        branch="bmad-loop/test-run/1-1-a",
        harvested_deferrals=[_harvest_record()],
        harvest_carry_commit_pending=True,
    )
    engine.state.tasks[task.story_key] = task
    save_state(engine.run_dir, engine.state)
    git(project.project, "merge", "--no-ff", "--no-commit", "side")
    head = rev_parse_head(project.project)

    resumed, _ = resume_engine(project, engine)
    with pytest.raises(RunPaused, match="did not start"):
        resumed._replay_unlatched_ledger_carries()

    (row,) = _rows(resumed, "merge-target-mid-merge")
    assert row["story_key"] == "1-1-a" and row["branch"] == task.branch
    assert git(project.project, "rev-parse", "MERGE_HEAD") == side_sha  # left intact
    assert rev_parse_head(project.project) == head  # nothing committed
    assert _main_harvest_entries(project) == []  # nothing appended
    assert _harvest_carry_events(resumed) == []
    assert load_state(resumed.run_dir).tasks["1-1-a"].harvest_carry_commit_pending is True

    git(project.project, "merge", "--abort")
    final, _ = resume_engine(project, resumed)
    final._replay_unlatched_ledger_carries()

    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert load_state(final.run_dir).tasks["1-1-a"].harvest_carry_commit_pending is False
    assert "carry harvested findings from 1-1-a" in git(project.project, "log", "-1", "--format=%s")


def test_isolated_defer_carry_pauses_while_the_main_checkout_is_off_its_target(project):
    """An isolated unit that defers with a harvest carries it into the main checkout
    before the terminal save — a write outside `_merge_local`, so `_defer` asks
    `require_integration_target` itself. The operator checked out another branch
    during the last review pass: the defer pauses (`merge-target-not-checked-out`)
    short of DEFERRED, nothing carried. Once the target is back, a plain resume
    re-enters the defer (`resume-defer`) and carries the harvest, zero sessions.

    Ablation, performed: drop the `require_integration_target` call in `_defer`'s
    isolated arm and the first run defers straight through, carrying the harvest
    into the checkout of `elsewhere`."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    last_review = wt_review_effect(project, "1-1-a", clean=False, patched=1)

    def last_review_then_operator_checkout(spec):
        result = last_review(spec)
        git(project.project, "checkout", "-q", "-b", "elsewhere")
        return result

    script = [wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY])]
    script += [wt_review_effect(project, "1-1-a", clean=False, patched=1) for _ in range(2)]
    script += [last_review_then_operator_checkout]
    engine, _ = make_engine(project, script, policy=wt_policy(keep_failed=False, limits=_NO_DAMP))
    summary = engine.run()

    assert summary.paused and not summary.crashed and summary.deferred == 0
    (row,) = _rows(engine, "merge-target-not-checked-out")
    assert row["story_key"] == "1-1-a" and row["checked_out_branch"] == "elsewhere"
    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase != Phase.DEFERRED and task.harvested_deferrals
    assert "story-deferred" not in journal_kinds(engine)
    assert _harvest_carry_events(engine) == []
    assert not project.deferred_work.exists()  # nothing carried into `elsewhere`
    elsewhere_head = rev_parse_head(project.project)
    assert git(project.project, "rev-parse", "main") == elsewhere_head  # no commit there

    git(project.project, "checkout", "-q", "main")
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.deferred == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert "resume-defer" in journal_kinds(resumed)
    assert load_state(resumed.run_dir).tasks["1-1-a"].phase == Phase.DEFERRED
    assert [entry.title for entry in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert git(project.project, "rev-parse", "elsewhere") == elsewhere_head


def test_isolated_defer_without_a_harvest_never_waits_on_the_integration_lock(project, monkeypatch):
    """An isolated unit that defers with nothing harvested writes nothing into the
    main checkout — its carry is a no-op — so `_defer` takes the cross-run
    integration lock only when there is a harvest to carry. While another run
    holds the lock the unit still reaches DEFERRED, with no wait and no pause.

    Ablation, performed: drop the `if task.harvested_deferrals:` gate in `_defer`'s
    isolated arm and the defer waits on the held lock (`integration-lock-wait`),
    then pauses on its timeout instead of deferring."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project, _defer_script(project, "1-1-a"), policy=wt_policy(limits=_NO_DAMP)
    )
    monkeypatch.setattr(engine._worktree_flow, "_integration_lock_timeout_s", lambda: 0.2)

    with hold_integration_lock(project):
        summary = engine.run()

    assert summary.deferred == 1 and not summary.paused and not summary.crashed
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED and not task.harvested_deferrals
    assert _rows(engine, "integration-lock-wait") == []
    assert _rows(engine, "integration-lock-timeout") == []
    assert "story-deferred" in journal_kinds(engine)


def test_no_payload_unit_paused_before_its_merge_lands_on_resume(project, monkeypatch):
    """A stories-mode isolated unit records no carry payload at all — no board
    advance, no harvest, no closes. When its integration paused BEFORE merging
    (here: another run held the integration lock past the timeout), its code lives
    only on the unit branch. This run holds it BUILT, which the replay always
    lands; a state saved by a bmad-loop that predates BUILT recorded the same unit
    DONE (DW-662), and the replay filter still replays that one while its landing
    is owed (commit recorded, no `unit-merged` row, mount on disk): a plain resume
    merges it with zero sessions, rather than skipping it and letting run-end GC
    force-delete the branch holding the work.

    Ablation, performed: drop the landing-owed clause from
    `_replay_unlatched_ledger_carries`'s filter and the resume never merges the
    unit — the work never reaches the target."""
    from test_stories_engine import (
        _stories_policy,
        entry,
    )
    from test_stories_engine import make_engine as make_stories_engine
    from test_stories_engine import resume_engine as resume_stories_engine
    from test_stories_engine import (
        setup_stories,
        stories_dev_effect,
    )

    setup_stories(project, [entry("1")])
    engine, _ = make_stories_engine(
        project,
        [stories_dev_effect()],
        policy=_stories_policy(scm=ScmPolicy(isolation="worktree")),
    )
    monkeypatch.setattr(engine._worktree_flow, "_integration_lock_timeout_s", lambda: 0.2)

    with hold_integration_lock(project):
        summary = engine.run()

    assert summary.paused and not summary.crashed
    assert "another run is integrating" in (engine.state.paused_reason or "")
    state = load_state(engine.run_dir)
    task = state.tasks["1"]
    assert task.phase == Phase.BUILT and task.commit_sha
    assert task.worktree_path and Path(task.worktree_path).is_dir()
    # the pre-BUILT shape: the same unit, saved DONE before its merge-back
    task.phase = Phase.DONE
    save_state(engine.run_dir, state)
    # premise: every carry payload the filter names is empty — only the owed
    # landing can make the replay take this unit
    assert not (
        task.harvested_deferrals
        or task.bundle_closes_intended
        or task.story_closes_intended
        or task.board_advance_intended
        or task.dw_ids
        or task.ticket_done_pending
        or task.ticket_park_pending
        or task.ticket_commit_pending
    )
    assert "unit-merged" not in journal_kinds(engine)
    assert "work for 1" not in (project.project / "src.txt").read_text()

    resumed, adapter = resume_stories_engine(project, engine, [])
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert adapter.sessions == []
    assert "unit-merged" in journal_kinds(resumed)
    assert "work for 1" in (project.project / "src.txt").read_text()


def test_worktree_merge_conflict_escalates_and_keeps_branch(project):
    """A unit whose ff-only merge can't fast-forward (target diverged) escalates
    cleanly without an illegal DONE->ESCALATED transition, keeping its branch."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="ff"),
    )
    # diverge the target right after the worktree is cut so ff-only cannot apply
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        (project.project / "diverge.txt").write_text("target moved\n")
        git(project.project, "add", "-A")
        git(project.project, "commit", "-q", "-m", "target diverges")
        return unit

    eng.open_unit_workspace = diverging_open
    try:
        summary = engine.run()
    finally:
        eng.open_unit_workspace = real_open

    assert summary.paused and summary.escalated == 1
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    # the unit branch is kept for manual merge
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def _run_with_target_append(project, policy):
    """Run one unit whose dev session appends to `src.txt` while the target, right
    after the worktree is cut, appends its own line to the same file — the
    `test_worktree_merge_conflict_escalates_and_keeps_branch` divergence, on the
    one path both sides touch."""
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=policy,
    )
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        src = project.project / "src.txt"
        src.write_text(src.read_text() + "target line\n")
        git(project.project, "add", "-A")
        git(project.project, "commit", "-q", "-m", "target appends")
        return unit

    eng.open_unit_workspace = diverging_open
    try:
        summary = engine.run()
    finally:
        eng.open_unit_workspace = real_open
    return engine, summary


def _shared_append_policy(strategy: str, shared_append: tuple[str, ...]) -> Policy:
    return replace(
        wt_policy(merge_strategy=strategy), parallel=ParallelPolicy(shared_append=shared_append)
    )


@pytest.mark.parametrize("strategy", ["merge", "squash"])
def test_shared_append_path_appended_on_both_sides_lands(project, strategy):
    """R1: a `[parallel] shared_append` path appended on both the target and the
    unit composes with git's union driver in the candidate, so the unit lands and
    the file holds the target's line, then the unit's. `candidate-composed` names
    the list, and the attributes file lives in the run dir.

    Ablation, performed: drop the `config=` argument from `_prepare_candidate`'s
    `merge_branch` call and both rows escalate the content conflict instead."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, summary = _run_with_target_append(
        project, _shared_append_policy(strategy, ("src.txt",))
    )

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    assert (project.project / "src.txt").read_text() == (
        "original\ntarget line\nchange for 1-1-a\n"
    )
    composed = [e for e in engine.journal.entries() if e["kind"] == "candidate-composed"]
    assert [e.get("shared_append") for e in composed] == [["src.txt"]]
    assert "shared-append-overridden" not in journal_kinds(engine)
    assert (engine.run_dir / "shared-append.attributes").read_bytes() == (b"/src.txt merge=union\n")
    assert not (project.project / ".gitattributes").exists()


def test_shared_append_leaves_an_unlisted_conflict_escalating(project):
    """R2: only listed paths compose by union; a conflict on any other path
    escalates exactly as before."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, summary = _run_with_target_append(
        project, _shared_append_policy("merge", ("CHANGELOG.md",))
    )

    assert summary.paused and summary.escalated == 1
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    assert "candidate-composed" not in journal_kinds(engine)
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def test_shared_append_unset_composes_with_no_attributes_override(project, monkeypatch):
    """R3: the default empty list writes no attributes file and the merge argv
    carries no `-c core.attributesFile`; the conflict escalates as today."""
    seen: list[list[str]] = []
    real_run_git = verify._run_git

    def spy(argv, *a, **k):
        seen.append(list(argv))
        return real_run_git(argv, *a, **k)

    monkeypatch.setattr(verify, "_run_git", spy)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, summary = _run_with_target_append(project, wt_policy(merge_strategy="merge"))

    assert summary.paused and summary.escalated == 1
    merges = [argv for argv in seen if "merge" in argv and "--no-ff" in argv]
    assert merges, "the candidate merge never ran"
    assert not any(arg.startswith("core.attributesFile=") for argv in merges for arg in argv)
    assert not (engine.run_dir / "shared-append.attributes").exists()
    assert "shared-append-overridden" not in journal_kinds(engine)


def test_shared_append_overridden_by_repo_attributes_is_journaled(project):
    """R4: a tracked `.gitattributes` outranks the run's `core.attributesFile`, so a
    listed path it gives `merge=binary` keeps that driver. The override is journaled
    (`shared-append-overridden`, path -> value) and the compose runs normally: the
    conflict escalates.

    Ablation: drop the journal row in `_shared_append_config` and this reddens."""
    (project.project / ".gitattributes").write_text("src.txt merge=binary\n")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, summary = _run_with_target_append(project, _shared_append_policy("merge", ("src.txt",)))

    assert summary.paused and summary.escalated == 1
    rows = [e for e in engine.journal.entries() if e["kind"] == "shared-append-overridden"]
    assert [(r["story_key"], r["overridden"]) for r in rows] == [("1-1-a", {"src.txt": "binary"})]


def test_shared_append_unreadable_global_attributes_escalates(project):
    """R6: a global attributes file that exists but cannot be read is a compose
    failure, escalated with the git-or-filesystem class, never an empty copy."""
    unreadable = project.project.parent / "global-attrs-dir"
    unreadable.mkdir()
    git(project.project, "config", "core.attributesFile", unreadable.as_posix())
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, summary = _run_with_target_append(project, _shared_append_policy("merge", ("src.txt",)))

    assert summary.paused and summary.escalated == 1
    reason = next(e for e in engine.journal.entries() if e["kind"] == "story-escalated")["reason"]
    assert "git or the filesystem failed" in reason
    assert "candidate-composed" not in journal_kinds(engine)
    assert not (engine.run_dir / "shared-append.attributes").exists()


def _run_nested_with_target_append(project, shared_append, *, tracked_attributes=None):
    """`_run_with_target_append` under nested roots (the project at `<repo>/app`):
    the target and the unit each append to the PROJECT's `app/src.txt`, while the
    checkout root's own `src.txt` stays untouched on both sides."""
    paths = nested_repo_root_paths(project)
    if tracked_attributes is not None:
        (paths.project / ".gitattributes").write_text(tracked_attributes)
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    base = wt_dev_effect(paths, "1-1-a", write_src=False, followup_review=False)

    def dev(spec):
        src = spec.cwd / "src.txt"  # the mount project's file: `<mount>/app/src.txt`
        src.write_text(src.read_text() + "change for 1-1-a\n")
        return base(spec)

    engine, _ = make_engine(
        paths,
        [dev],
        policy=_shared_append_policy("merge", shared_append),
    )
    engine.state.repo_root = str(paths.repo_root)  # as runsetup stamps it at run start
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        src = paths.project / "src.txt"
        src.write_text(src.read_text() + "target line\n")
        git(paths.repo_root, "add", "-A")
        git(paths.repo_root, "commit", "-q", "-m", "target appends")
        return unit

    eng.open_unit_workspace = diverging_open
    try:
        summary = engine.run()
    finally:
        eng.open_unit_workspace = real_open
    return paths, engine, summary


def test_shared_append_nested_project_anchors_on_the_project_offset(project):
    """A project nested at `<repo>/app`: a listed project-relative `src.txt` names
    `app/src.txt` in the whole-repository candidate, so the rule is
    `/app/src.txt merge=union` and the unit lands; the checkout root's `src.txt`
    gets no rule.

    Ablation, performed: drop the offset prefix in `_shared_append_config` and the
    rule reads `/src.txt`, so `app/src.txt` conflicts and the unit escalates."""
    paths, engine, summary = _run_nested_with_target_append(project, ("src.txt",))

    assert summary.done == 1 and not summary.paused and summary.escalated == 0, journal_kinds(
        engine
    )
    assert (paths.project / "src.txt").read_text() == "original\ntarget line\nchange for 1-1-a\n"
    assert (engine.run_dir / "shared-append.attributes").read_bytes() == (
        b"/app/src.txt merge=union\n"
    )
    composed = [e for e in engine.journal.entries() if e["kind"] == "candidate-composed"]
    assert [e.get("shared_append") for e in composed] == [["src.txt"]]
    assert "shared-append-overridden" not in journal_kinds(engine)


def test_shared_append_nested_override_is_journaled_by_the_listed_path(project):
    """Under nested roots the `check-attr` probe asks about `app/src.txt`, and the
    `shared-append-overridden` row names the path as the policy lists it."""
    _paths, engine, summary = _run_nested_with_target_append(
        project, ("src.txt",), tracked_attributes="src.txt merge=binary\n"
    )

    assert summary.paused and summary.escalated == 1
    rows = [e for e in engine.journal.entries() if e["kind"] == "shared-append-overridden"]
    assert [(r["story_key"], r["overridden"]) for r in rows] == [("1-1-a", {"src.txt": "binary"})]


def test_shared_append_has_no_effect_under_ff(project):
    """Under `merge_strategy = "ff"`, which never content-merges, `shared_append`
    is inert: the compose neither reads the global attributes file nor writes
    the run's, and `candidate-composed` does not name the list. The unreadable
    global attributes file (an R6 fault under `merge`) proves the step never ran.

    Ablation, performed: drop the `strategy == "ff"` guard in `_prepare_candidate`
    and this unit escalates on the unreadable file instead of landing."""
    unreadable = project.project.parent / "global-attrs-dir"
    unreadable.mkdir()
    git(project.project, "config", "core.attributesFile", unreadable.as_posix())
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_shared_append_policy("ff", ("src.txt",)),
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    composed = [e for e in engine.journal.entries() if e["kind"] == "candidate-composed"]
    assert len(composed) == 1 and "shared_append" not in composed[0]
    assert not (engine.run_dir / "shared-append.attributes").exists()


def test_host_loss_in_unit_escalation_notify_leaves_escalated_on_disk(project, monkeypatch):
    """DW-629. A worktree provisioning refusal escalates through `escalate_unit`,
    which journals `story-escalated`, then notifies. It saves ESCALATED before the
    notify, so a host loss inside a slow notify command leaves it on disk.

    The test snapshots `state.json` inside the notify, because `run()`'s `finally`
    save would otherwise persist the in-memory phase and hide the boundary.

    Ablation, performed: move `self._save()` back below `gates.notify` in
    `escalate_unit` and the snapshot no longer records ESCALATED."""
    from bmad_loop import gates

    class HostLoss(BaseException):
        pass

    def refuse(*_args, **_kwargs):
        raise verify.GitError("simulated provisioning refusal")

    monkeypatch.setattr(worktree_flow, "provision_worktree", refuse)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    state_file = engine.run_dir / "state.json"
    durable: list[bytes] = []

    def host_dies_in_notify(*_args, **_kwargs):
        if not durable and "story-escalated" in journal_kinds(engine):
            durable.append(state_file.read_bytes())
            raise HostLoss

    monkeypatch.setattr(gates, "notify", host_dies_in_notify)
    with pytest.raises(HostLoss):
        engine.run()
    state_file.write_bytes(durable[0])

    assert adapter.sessions == []
    assert "cannot safely provision the worktree for 1-1-a" in (
        next(e for e in engine.journal.entries() if e["kind"] == "story-escalated")["reason"]
    )
    assert load_state(engine.run_dir).tasks["1-1-a"].phase == Phase.ESCALATED


def test_host_loss_in_worktree_open_failure_notify_leaves_deferred_on_disk(project, monkeypatch):
    """DW-630. A worktree open that raises `verify.GitError` defers the unit: the
    arm sets DEFERRED, journals `worktree-open-failed`, then notifies. It saves
    DEFERRED before the notify, so a host loss inside a slow notify command leaves
    it on disk instead of PENDING, which a resume would retry.

    The test snapshots `state.json` inside the notify, because `run()`'s `finally`
    save would otherwise persist the in-memory phase and hide the boundary.

    Ablation, performed: move `self._save()` back below `gates.notify` in the
    worktree-open `GitError` arm and the snapshot records PENDING."""
    import bmad_loop.engine as eng
    from bmad_loop import gates

    class HostLoss(BaseException):
        pass

    def refuse(*_args, **_kwargs):
        raise verify.GitError("simulated worktree open refusal")

    monkeypatch.setattr(eng, "open_unit_workspace", refuse)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    state_file = engine.run_dir / "state.json"
    durable: list[bytes] = []

    def host_dies_in_notify(*_args, **_kwargs):
        if not durable and "worktree-open-failed" in journal_kinds(engine):
            durable.append(state_file.read_bytes())
            raise HostLoss

    monkeypatch.setattr(gates, "notify", host_dies_in_notify)
    with pytest.raises(HostLoss):
        engine.run()
    assert durable, "the worktree-open failure never reached its notify"
    state_file.write_bytes(durable[0])

    assert adapter.sessions == []
    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    assert task.defer_reason == "could not open worktree: simulated worktree open refusal"


def test_worktree_merge_escalation_patch_carries_a_pinned_hook_config_edit(project, monkeypatch):
    """DW-501: a DONE unit whose merge-back fails is escalated through
    `keep_branch_and_escalate`, whose `changes.patch` must record a story edit to a
    skip-worktree-pinned hook config just as a DEFERRED unit's does (DW-479). The
    worktree is kept, and so is the pinned-config record.

    Ablation: drop `forensic_extra=` from `keep_branch_and_escalate`'s
    `close_unit_workspace` call and the patch lacks the pinned section."""
    _track_hook_config(project)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [
            _editing_hook_config(wt_dev_effect(project, "1-1-a")),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
        policy=wt_policy(merge_strategy="ff"),
    )
    attach_profile(adapter)
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        (project.project / "diverge.txt").write_text("target moved\n")
        git(project.project, "add", "-A")
        git(project.project, "commit", "-q", "-m", "target diverges")
        return unit

    monkeypatch.setattr(eng, "open_unit_workspace", diverging_open)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert Path(task.worktree_path).is_dir()
    _assert_patch_carries_the_pinned_edit(engine.run_dir / "failed" / "1-1-a" / "changes.patch")
    assert set(task.pinned_config_rewrites) == {".claude/settings.json"}


def test_branch_per_run_escalation_pauses_without_dispatching_next_unit(project):
    """Issue #138 scoping guard: the shared-branch collision cascade is a property
    of the DEFER path, which *returns* and lets the loop dispatch the next unit
    into the held branch. A merge-conflict escalation instead *pauses* the run
    (RunPaused), so under branch_per=run no sibling is ever dispatched while the
    kept worktree holds the shared branch — there is nothing to detach here, and
    on resume the re-armed unit's worktree is freed by the resume-restart discard
    (see test_worktree_crash_restart_discards_stale_worktree) before any mount."""
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(branch_per="run", merge_strategy="ff"),
    )
    # diverge the target right after the (shared) worktree is cut so ff-only merge
    # of 1-1-a cannot fast-forward → escalate + pause
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        if not (project.project / "diverge.txt").exists():
            (project.project / "diverge.txt").write_text("target moved\n")
            git(project.project, "add", "-A")
            git(project.project, "commit", "-q", "-m", "target diverges")
        return unit

    eng.open_unit_workspace = diverging_open
    try:
        summary = engine.run()
    finally:
        eng.open_unit_workspace = real_open

    assert summary.paused and summary.escalated == 1
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    # the run halted at the escalation: 1-2-b was never dispatched, so the
    # shared-branch collision that cascades the DEFER path cannot arise here
    assert "1-2-b" not in engine.state.tasks
    assert "worktree-open-failed" not in journal_kinds(engine)


# ----------------------------------------------------------------- resume


def test_worktree_reopen_reabsolutizes_both_spec_ownership_paths(project, tmp_path):
    """Portable relative spec ownership is rebound to the live mounted worktree.

    Ablation: remove ``dispatched_spec_file`` from reopen_unit's rebase fields and
    this test fails alone on the attempt-owned path while accepted spec rebasing stays green.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_VERIFY)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/dispatched.md"

    reopened = engine._reopen_unit(task)

    assert reopened.path == unit.path
    assert task.spec_file == str(unit.path / "_bmad-output/accepted.md")
    assert task.dispatched_spec_file == str(unit.path / "_bmad-output/dispatched.md")

    outside_spec = str(tmp_path / "outside-accepted.md")
    outside_dispatched = str(tmp_path / "outside-dispatched.md")
    task.spec_file = outside_spec
    task.dispatched_spec_file = outside_dispatched
    engine._reopen_unit(task)
    assert task.spec_file == outside_spec
    assert task.dispatched_spec_file == outside_dispatched


def test_reopen_rejects_existing_directory_that_is_not_the_recorded_worktree(project, monkeypatch):
    """A plain directory below main must not make git fall back to main on resume."""
    from bmad_loop.engine import RunPaused

    engine, _ = make_engine(project, [], policy=wt_policy())
    fake = engine.run_dir / "worktrees" / "plain-directory"
    fake.mkdir(parents=True)
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.COMMITTING,
        worktree_path=str(fake),
        branch="bmad-loop/test-run/1-1-a",
    )
    engine.state.tasks[task.story_key] = task
    finalized: list[Path] = []
    monkeypatch.setattr(
        engine, "_finalize_commit_phase", lambda _task: finalized.append(engine.workspace.root)
    )

    with pytest.raises(RunPaused, match="gone or unopenable"):
        engine._finish_inflight()

    assert finalized == []
    assert task.phase == Phase.ESCALATED
    assert engine.workspace.root == project.project


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_reopen_rejects_symlink_alias_to_recorded_worktree(project, monkeypatch):
    """A retargetable alias is not the exact persisted mount ownership claim."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [], policy=wt_policy())
    engine.state.target_branch = "main"
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    alias = unit.path.parent / "recorded-alias"
    alias.symlink_to(unit.path, target_is_directory=True)
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.COMMITTING,
        worktree_path=str(alias),
        branch=unit.branch,
        baseline_commit=unit.baseline,
    )
    engine.state.tasks[task.story_key] = task
    finalized: list[Path] = []
    monkeypatch.setattr(
        engine, "_finalize_commit_phase", lambda _task: finalized.append(engine.workspace.root)
    )

    with pytest.raises(RunPaused, match="gone or unopenable"):
        engine._finish_inflight()

    assert finalized == []
    assert task.phase == Phase.ESCALATED


@pytest.mark.parametrize("checkout", ["wrong-branch", "detached"])
def test_reopen_rejects_registered_mount_on_wrong_recorded_branch(project, monkeypatch, checkout):
    """Registration is not ownership when the linked checkout changed branch."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [], policy=wt_policy())
    engine.state.target_branch = "main"
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    if checkout == "wrong-branch":
        git(unit.path, "checkout", "-q", "-b", "operator-branch")
    else:
        git(unit.path, "checkout", "-q", "--detach")
    assert verify.worktree_is_registered(project.project, unit.path)
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.COMMITTING,
        worktree_path=str(unit.path),
        branch=unit.branch,
        baseline_commit=unit.baseline,
    )
    engine.state.tasks[task.story_key] = task
    finalized: list[Path] = []
    monkeypatch.setattr(
        engine, "_finalize_commit_phase", lambda _task: finalized.append(engine.workspace.root)
    )

    with pytest.raises(RunPaused, match="not recorded branch"):
        engine._finish_inflight()

    assert finalized == []
    assert task.phase == Phase.ESCALATED


@pytest.mark.parametrize("damage", ["missing-marker", "foreign-repository"])
def test_reopen_rejects_corrupted_but_registered_mount(project, monkeypatch, damage):
    """Toplevel and common-dir identity fail closed before any continuation."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [], policy=wt_policy())
    engine.state.target_branch = "main"
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    if damage == "missing-marker":
        (unit.path / ".git").unlink()
    else:
        shutil.rmtree(unit.path)
        unit.path.mkdir()
        git(unit.path, "init", "-q")
        git(unit.path, "config", "user.email", "test@example.com")
        git(unit.path, "config", "user.name", "Test User")
        git(unit.path, "commit", "--allow-empty", "-q", "-m", "foreign root")
    assert unit.path.resolve() in [path.resolve() for path in worktree_list(project.project)]
    assert not verify.worktree_is_registered(project.project, unit.path)
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.COMMITTING,
        worktree_path=str(unit.path),
        branch=unit.branch,
        baseline_commit=unit.baseline,
    )
    engine.state.tasks[task.story_key] = task
    finalized: list[Path] = []
    monkeypatch.setattr(
        engine, "_finalize_commit_phase", lambda _task: finalized.append(engine.workspace.root)
    )

    with pytest.raises(RunPaused, match="gone or unopenable"):
        engine._finish_inflight()

    assert finalized == []
    assert task.phase == Phase.ESCALATED


def test_restart_arm_anchors_spec_ownership_before_it_discards_the_mount(project, monkeypatch):
    """The restart arm destroys the only tree that can resolve the persisted spelling.

    `_finish_inflight`'s restart arm is the one arm that never calls `reopen_unit`:
    it discards the worktree, clears `task.worktree_path` and saves. Both spec paths
    are persisted RELATIVE to that mount (`model._serialized_worktree_path`), so
    without a re-anchor the save leaves a worktree-relative spelling beside an empty
    `worktree_path`, and the next resume resolves it against the MAIN checkout — which
    carries the same layout, so `recovery_flow._attempt_owned_spec` finds exactly one
    candidate and `spec_within_roots` accepts it. The snapshot restore then rewrites
    the operator's own copy. Anchored on the mount instead, the binding names a tree
    that no longer exists and recovery refuses it loudly.

    Graded at the discard rather than after it: the ordering is the whole property, and
    `_run_story` rebinds the field moments later, so a post-hoc assertion would pass
    with the re-anchor deleted.

    Ablation: drop `task.rebase_spec_paths_on(...)` from `_finish_inflight` and both
    assertions fail with the bare relative spellings.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/dispatched.md"
    engine.state.tasks["1-1-a"] = task

    seen: dict[str, str | None] = {}

    class _StopAtDiscard(Exception):
        pass

    def _spy(*_args, **_kwargs):
        seen["spec_file"] = task.spec_file
        seen["dispatched_spec_file"] = task.dispatched_spec_file
        raise _StopAtDiscard

    monkeypatch.setattr("bmad_loop.engine.discard_worktree", _spy)

    with pytest.raises(_StopAtDiscard):
        engine._finish_inflight()

    assert seen["spec_file"] == str(unit.path / "_bmad-output/accepted.md")
    assert seen["dispatched_spec_file"] == str(unit.path / "_bmad-output/dispatched.md")


def _discard_reporting(line: str):
    """A `discard_worktree` stand-in that reports ``line`` through the caller's
    ``on_teardown_degraded`` — the seam the private-submodule-clone probe uses."""

    def discard(*_args, on_teardown_degraded=None, **_kwargs):
        assert on_teardown_degraded is not None, "caller passed no teardown callback"
        on_teardown_degraded(line)

    return discard


def test_restart_discard_journals_what_the_teardown_degrades(project, monkeypatch):
    """`_discard_unit_for_restart` wires `discard_worktree`'s teardown callback to the
    journal, so a destroyed worktree-private submodule clone is recorded.

    Ablation (performed): drop `on_teardown_degraded=` from the engine's
    `discard_worktree` call and this FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(engine.run_dir / "worktrees" / "1-1-a")
    engine.state.tasks["1-1-a"] = task
    monkeypatch.setattr("bmad_loop.engine.discard_worktree", _discard_reporting("probe line"))

    engine._discard_unit_for_restart(task)

    rows = [e for e in engine.journal.entries() if e["kind"] == "worktree-teardown-degraded"]
    assert [(r["story_key"], r["error"]) for r in rows] == [("1-1-a", "probe line")]


def test_restart_arm_clears_the_baseline_it_measured_in_the_discarded_mount(project, monkeypatch):
    """`baseline_commit`/`baseline_untracked` describe the mount and must die with it.

    `_dev_phase` stamps both from `self.workspace.root` — the unit worktree under
    isolation. The restart arm discards that mount and saves, so leaving them set
    persists two operands that describe a tree which no longer exists. Any later
    resume finding `worktree_path` empty takes the `elif task.baseline_commit:` leg
    into `recovery_flow.rollback_or_pause` against the MAIN checkout, and neither
    operand fails loud there: linked worktrees share the object database, so the
    baseline still resolves and a reset onto it succeeds, while a fresh worktree's
    empty untracked snapshot makes `verify._rollback_cleanup_plan` treat every
    untracked file in the operator's checkout as this attempt's debris.

    Asserted on the DURABLE state, not the in-memory task: state.json is what the
    next resume reads, and the save happens between the discard and the re-run.

    Ablation: drop the two `= None` clears from `_discard_unit_for_restart` and the
    baseline assertions fail while the `worktree_path` one stays green — which is
    precisely the split that made this reachable.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.worktree_identity = (1, 2)  # recorded at the mint (DW-446)
    task.branch = unit.branch
    task.baseline_commit = rev_parse_head(unit.path)
    task.baseline_untracked = []  # a fresh mount is a tracked-only checkout
    engine.state.tasks["1-1-a"] = task

    class _StopBeforeRerun(Exception):
        pass

    def _stop(*_args, **_kwargs):
        raise _StopBeforeRerun

    monkeypatch.setattr(engine, "_run_story", _stop)

    with pytest.raises(_StopBeforeRerun):
        engine._finish_inflight()

    saved = load_state(engine.run_dir).tasks["1-1-a"]
    assert saved.worktree_path == ""
    assert saved.worktree_identity is None  # cleared with the path (DW-446)
    assert saved.branch == ""
    assert saved.baseline_commit is None
    assert saved.baseline_untracked is None


def test_restart_arm_leaves_a_spec_the_replacement_mount_can_bind(project, monkeypatch):
    """The property the re-anchor broke: after the discard, the fresh mount BINDS.

    `_finish_inflight` re-anchors `spec_file` onto the mount (correct — recovery must
    not resolve it against the main checkout), and the restart arm then DELETES that
    mount. Left absolute, the value names a tree that no longer exists:
    `verify.resolve_spec_path` passes an absolute path through untouched,
    `_dispatched_spec_for_attempt` resolves it `strict=True` and swallows the
    `FileNotFoundError`, and the fresh attempt starts unbound on a story whose spec is
    sitting in the replacement mount at the same relative place. Nothing downstream
    repairs it — `_record_dev_spec` no-ops while `spec_file` is set — so the repair
    prompt keeps naming the deleted path.

    Graded on the DURABLE state and then on the resolution itself, because the
    spelling is only a proxy: what matters is that the replacement mount answers with
    ITS copy, and neither the dead path nor the main checkout's identical layout.

    Ablation: drop `task.release_spec_paths_from_mount()` from
    `_discard_unit_for_restart` and this reddens on the durable-spelling assertion —
    the saved `spec_file` comes back absolute into the deleted mount, which is the
    state that shipped. That assertion fires before the binding one, so the binding
    assertion is not what the ablation proves; it is what states the CONSEQUENCE, and
    it holds the row to the replacement mount's copy rather than merely to some
    resolvable path (the main checkout carries the identical layout and would answer
    a relative value too, from the wrong tree).
    """
    from bmad_loop import verify
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    rel = "_bmad-output/implementation-artifacts/spec-1-1-a.md"
    (unit.path / rel).parent.mkdir(parents=True, exist_ok=True)
    (unit.path / rel).write_text("---\nstatus: ready-for-dev\n---\n", encoding="utf-8")

    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    # persisted RELATIVE, exactly as `_serialized_worktree_path` writes it — the
    # re-anchor inside `_finish_inflight` is what makes it absolute
    task.spec_file = rel
    task.dispatched_spec_file = rel
    task.dispatched_spec_snapshot = b"pre-launch bytes"
    engine.state.tasks["1-1-a"] = task

    class _StopBeforeRerun(Exception):
        pass

    monkeypatch.setattr(
        engine, "_run_story", lambda *a, **k: (_ for _ in ()).throw(_StopBeforeRerun())
    )

    with pytest.raises(_StopBeforeRerun):
        engine._finish_inflight()

    saved = load_state(engine.run_dir).tasks["1-1-a"]
    assert saved.worktree_path == ""
    assert saved.spec_file == rel  # relative again, not absolute into the deleted tree
    assert saved.dispatched_spec_file is None  # the attempt died with its tree
    assert saved.dispatched_spec_snapshot is None

    # the replacement mount `_run_story` would have opened, carrying the same spec
    replacement = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    (replacement.path / rel).parent.mkdir(parents=True, exist_ok=True)
    (replacement.path / rel).write_text("---\nstatus: ready-for-dev\n---\n", encoding="utf-8")

    # the binding `_dispatched_spec_for_attempt` makes, against the live workspace
    bound = verify.resolve_spec_path(saved.spec_file, replacement.workspace.paths).resolve(
        strict=True
    )
    assert bound == (replacement.path / rel).resolve()


def test_finish_inflight_anchors_on_the_persisted_mount_not_the_live_isolation_policy(project):
    """The relative spelling is persisted state; `isolated` is re-read policy.

    `model._serialized_worktree_path` relativizes whenever `task.worktree_path` is
    set, but `_finish_inflight` gates its `reopen_unit` arms on
    `self._isolated and task.worktree_path` — and `self._isolated` comes from a policy
    file re-read on every resume, where an `isolation` change is journaled and never
    refused. Flip `[scm] isolation` to "none" between a crash and a resume and every
    arm runs without `reopen_unit` on a task whose paths are still mount-relative.

    The story gate stops the restart arm before it mutates anything, so what is graded
    is the re-anchor alone — and it must have happened despite `isolated` being false.

    Ablation: move `task.rebase_spec_paths_on(...)` inside the `if isolated:` arm (or
    delete it) and both assertions fail with the bare relative spellings. Note the
    sibling test above stays GREEN under that first ablation, which is why this row
    exists separately.
    """
    from bmad_loop.engine import RunPaused

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    assert not engine._isolated  # the premise: live policy says in-place

    mount = project.project / ".bmad-loop" / "runs" / "test-run" / "worktrees" / "1-1-a"
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(mount)  # ...but the persisted task still carries one
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/dispatched.md"
    engine.state.tasks["1-1-a"] = task
    write_gated_ledger(project, {"DW-1": ("open", ["gate: 1-1"])})

    with pytest.raises(RunPaused):
        engine._finish_inflight()

    assert task.spec_file == str(mount / "_bmad-output/accepted.md")
    assert task.dispatched_spec_file == str(mount / "_bmad-output/dispatched.md")


def test_isolation_flip_releases_the_units_baseline_before_the_in_place_rollback(
    project, monkeypatch
):
    """The mount-measured operands must not reach a rollback of the MAIN checkout.

    `[scm] isolation` is re-read on every resume and a change is journaled, never
    refused, so `worktree -> none` reaches the restart arm with a mount still recorded.
    That arm re-runs in place, and the leg below it hands `baseline_commit` /
    `baseline_untracked` to `recovery_flow.rollback_or_pause` — but both were stamped
    from `self.workspace.root`, the UNIT, and the workspace is now the main checkout.

    Neither operand fails loud there. Linked worktrees share the object database, so
    the unit baseline still resolves and a reset onto it succeeds; and a fresh
    worktree is a tracked-only checkout, so its empty `baseline_untracked` makes
    `verify._rollback_cleanup_plan` compute `untracked_files(repo) -
    baseline_untracked` as EVERY untracked file in the operator's own checkout. Under
    an auto-recovering cause those are deleted outright — the operator's own files,
    for a story that merely changed isolation mode.

    Graded on the rollback leg not being entered at all, rather than only on the
    cleared fields: the fields are the mechanism, the un-entered leg is the property.

    The mount's CLAIM and the mount's DIRECTORY are separated, and both are asserted.
    `worktree_path` names a directory and is also how `runs` answers the RETROSPECTIVE
    question — which tree owns the state this task already persisted (`task_spec_root`,
    `task_stories_root`) — so a task that keeps the field set while executing in the
    main checkout makes those readers answer for a tree the run has left. The directory
    itself stays: this arm did not build it, and a policy change is not an instruction
    to delete the operator's tree. The orphan is journaled so that is not silent.

    The PROSPECTIVE readers are deliberately absent from that list and from the
    assertions below. `redrive_base_ref` and `spec_reaches_the_redrive` describe the
    re-drive that has not happened yet, and they take the live isolation mode as a
    parameter rather than inferring it here — because `bmad-loop resolve` asks them in
    a separate process BEFORE this resume runs, where no amount of claim-clearing is
    visible. Asserting them here would grade the argument this test passes them, not
    the field it is about; `test_redrive_base_ref_reads_live_policy_not_the_recorded_mount`
    (tests/test_runs.py) carries that direction against both flips.

    Ablation: narrow the arm back to `release_spec_paths_from_mount()` and this
    reddens on the spy — the leg fires with the unit's operands, which is the state
    that would have deleted them. Separately, drop the `worktree_path = ""` and the
    claim assertions redden while the spy stays green, which is why both are here.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    assert not engine._isolated  # the premise: live policy says in-place

    mount = project.project / ".bmad-loop" / "runs" / "test-run" / "worktrees" / "1-1-a"
    (mount / "_bmad-output").mkdir(parents=True, exist_ok=True)
    (mount / "_bmad-output" / "accepted.md").write_text("# spec\n", encoding="utf-8")

    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(mount)  # the persisted mount the live policy ignores
    task.worktree_identity = (1, 2)  # recorded at the mint (DW-446)
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_snapshot = b"pre-launch bytes"
    # measured INSIDE the unit by `_dev_phase`; a fresh mount is tracked-only, which
    # is what makes the untracked half so destructive against another tree
    task.baseline_commit = rev_parse_head(project.project)
    task.baseline_untracked = []
    engine.state.tasks["1-1-a"] = task

    rolled: list[str] = []
    monkeypatch.setattr(engine, "_rollback_or_pause", lambda t, cause: rolled.append(cause))

    class _StopBeforeRerun(Exception):
        pass

    def _stop(*_a, **_k):
        raise _StopBeforeRerun

    monkeypatch.setattr(engine, "_run_story", _stop)

    with pytest.raises(_StopBeforeRerun):
        engine._finish_inflight()

    assert rolled == []  # the leg never ran, so the unit operands never travelled

    saved = load_state(engine.run_dir).tasks["1-1-a"]
    assert saved.baseline_commit is None
    assert saved.baseline_untracked is None
    assert saved.spec_file == "_bmad-output/accepted.md"  # relative again
    assert saved.dispatched_spec_file is None
    assert saved.dispatched_spec_snapshot is None

    # the CLAIM is dropped: the retrospective readers must now answer the main checkout
    assert saved.worktree_path == ""
    assert saved.worktree_identity is None  # cleared with the path (DW-446)
    assert saved.branch == ""
    assert runs.task_stories_root(saved, engine.state) == project.project
    assert runs.task_spec_root(saved, engine.state) == project.project

    # ...but the DIRECTORY is not deleted, and the orphan is on the record
    assert mount.is_dir()  # left standing: this arm did not build it
    assert "isolation-flip-orphaned-worktree" in journal_kinds(engine)


def test_isolation_flip_keeps_the_mount_for_an_accepted_continuation(project, monkeypatch):
    """Recorded ownership wins over live policy until accepted work is integrated.

    The worktree path is persisted state while ``self._isolated`` is live policy for
    the next attempt. A verified DEV_VERIFY continuation must therefore reopen the
    exact mount after ``worktree -> none`` instead of releasing its accepted spec and
    running in main.

    Ablation: gate the DEV_VERIFY reopen on ``self._isolated`` and the observed paths
    are released to main (and ``isolation-flip-orphaned-worktree`` is journaled).
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    assert not engine._isolated  # the premise: live policy says in-place

    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    mount = unit.path
    rel = "_bmad-output/accepted.md"
    (mount / rel).parent.mkdir(parents=True, exist_ok=True)
    (mount / rel).write_text("# spec\n", encoding="utf-8")

    task = StoryTask("1-1-a", 1, phase=Phase.DEV_VERIFY)
    task.worktree_path = str(mount)  # persisted ownership survives the policy flip
    task.branch = unit.branch
    task.spec_file = rel  # persisted RELATIVE, as `_serialized_worktree_path` writes it
    task.dispatched_spec_file = rel
    task.dispatched_spec_snapshot = b"pre-launch bytes"
    task.baseline_commit = unit.baseline
    task.baseline_untracked = []
    engine.state.tasks["1-1-a"] = task

    seen: dict[str, object] = {}
    monkeypatch.setattr(
        engine,
        "_resume_after_dev_verify",
        lambda t: seen.update(
            spec_file=t.spec_file,
            dispatched=t.dispatched_spec_file,
            worktree_path=t.worktree_path,
            baseline_commit=t.baseline_commit,
        ),
    )

    engine._finish_inflight()

    assert seen, "the DEV_VERIFY continuation arm never ran"
    assert seen["spec_file"] == str(mount / rel)
    assert seen["dispatched"] == str(mount / rel)
    assert seen["worktree_path"] == str(mount)
    assert seen["baseline_commit"] == rev_parse_head(project.project)
    assert "isolation-flip-orphaned-worktree" not in journal_kinds(engine)


def test_open_unit_workspace_reclaims_the_orphan_holding_its_mount_path(project):
    """A flip back to `worktree` is not blocked by the orphan the flip left behind.

    `unit_branch_name` and the mount path are both DETERMINISTIC in
    (run_id, unit_key, run_dir), so a re-mount targets the exact directory a previous
    mount used. `engine._release_orphaned_mount` deliberately leaves that directory
    standing when live policy drops isolation — a policy change is not an instruction
    to delete the tree — so a later flip BACK re-derives the same path and met a
    `git worktree add` that refuses both an existing target and a branch checked out
    elsewhere, deferring the task instead of resuming it.

    The BRANCH is deliberately spared by the reclaim: under `branch_per=run` this name
    is the SHARED run branch carrying commits earlier units already landed, so a
    force-delete would drop real work. The reclaim drops only the worktree, and the
    `branch_exists` fork re-mounts the branch from its own HEAD — which is what the
    committed file below grades.

    Ablation: delete the `discard_worktree(...)` call in `open_unit_workspace` and the
    second mount raises `GitError`; swap its `""` back to `branch` and `landed.txt` is
    gone because the shared branch was force-deleted.
    """
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "run", run_dir)

    first = open_unit_workspace(*args)
    (first.path / "landed.txt").write_text("earlier unit\n", encoding="utf-8")
    git(first.path, "add", "landed.txt")
    git(first.path, "commit", "-m", "landed on the shared run branch")

    # the orphan: nothing tore this down, exactly as the isolation flip leaves it
    assert first.path.is_dir()

    second = open_unit_workspace(*args)

    assert second.path == first.path  # the same deterministic mount point
    assert second.branch == first.branch
    # the branch was NOT force-deleted: the earlier unit's commit is still on it
    assert (second.path / "landed.txt").read_text(encoding="utf-8") == "earlier unit\n"


def test_story_remount_preserves_named_tip_and_restarts_from_pinned_base(project):
    """Story branches are attempt-local while the preserve ref keeps abandoned work."""
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    (first.path / "abandoned.txt").write_text("old attempt\n", encoding="utf-8")
    git(first.path, "add", "abandoned.txt")
    git(first.path, "commit", "-q", "-m", "abandoned story attempt")
    old_tip = rev_parse_head(first.path)

    (project.project / "advanced.txt").write_text("new base\n", encoding="utf-8")
    git(project.project, "add", "advanced.txt")
    git(project.project, "commit", "-q", "-m", "advance requested base")
    pinned_base = rev_parse_head(project.project)

    second = open_unit_workspace(*args)

    preserve_ref = f"attempt-preserve/test-run-{old_tip[:8]}"
    assert rev_parse_head(second.path) == pinned_base
    assert not (second.path / "abandoned.txt").exists()
    assert (second.path / "advanced.txt").read_text(encoding="utf-8") == "new base\n"
    assert git(project.project, "rev-parse", preserve_ref) == old_tip


def test_story_remount_without_unique_commits_still_moves_to_advanced_base(project):
    """Reset is unconditional for story scope, not coupled to preservation work.

    Ablation: nest ``reset_branch_if_tip`` under ``if commits`` and this leaves the
    replacement at the original base because there is no abandoned commit to park.
    """
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    old_base = rev_parse_head(first.path)

    (project.project / "advanced-without-abandoned.txt").write_text("new base\n")
    git(project.project, "add", "advanced-without-abandoned.txt")
    git(project.project, "commit", "-q", "-m", "advance requested base")
    advanced = rev_parse_head(project.project)

    second = open_unit_workspace(*args)

    assert old_base != advanced
    assert rev_parse_head(second.path) == advanced
    assert (second.path / "advanced-without-abandoned.txt").read_text() == "new base\n"


def test_new_story_workspace_uses_base_sha_pinned_before_ref_moves(project, monkeypatch):
    """A moving requested branch cannot change the operation's selected snapshot."""
    from bmad_loop.workspace import open_unit_workspace

    real_resolve = verify.rev_parse_revision
    observed: dict[str, str] = {}

    def resolve_then_advance(repo, revision):
        pinned = real_resolve(repo, revision)
        if revision == "main" and "pinned" not in observed:
            observed["pinned"] = pinned
            (project.project / "late-base-move.txt").write_text("too late\n")
            git(project.project, "add", "late-base-move.txt")
            git(project.project, "commit", "-q", "-m", "concurrent base move")
            observed["advanced"] = rev_parse_head(project.project)
        return pinned

    monkeypatch.setattr(verify, "rev_parse_revision", resolve_then_advance)
    unit = open_unit_workspace(
        project.project,
        project,
        "test-run",
        "1-1-pinned",
        "main",
        "story",
        project.project / ".bmad-loop" / "runs" / "test-run",
    )

    assert observed["pinned"] != observed["advanced"]
    assert rev_parse_head(unit.path) == observed["pinned"]
    assert not (unit.path / "late-base-move.txt").exists()


def test_story_remount_preservation_failure_keeps_old_tip_and_mount(project, monkeypatch):
    """Preservation must complete before either the story ref or mount is discarded.

    INVERSE ablation: catch the preservation error and continue to reset/discard;
    then the old branch tip and mounted directory assertions fail.
    """
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    git(first.path, "commit", "--allow-empty", "-q", "-m", "abandoned story attempt")
    old_tip = rev_parse_head(first.path)
    monkeypatch.setattr(
        verify,
        "preserve_commits",
        lambda *_a, **_k: (_ for _ in ()).throw(verify.GitError("preserve refused")),
    )

    with pytest.raises(verify.GitError, match="preserve refused"):
        open_unit_workspace(*args)

    assert git(project.project, "rev-parse", first.branch) == old_tip
    assert first.path.is_dir()


def test_story_remount_cas_failure_keeps_concurrent_tip_and_mount(project, monkeypatch):
    """A rival branch move after preservation is never overwritten by reclaim.

    INVERSE ablation: remove the expected-old operand from ``update-ref`` and the
    concurrently created tip is reset to main instead of surviving.
    """
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    git(first.path, "commit", "--allow-empty", "-q", "-m", "abandoned story attempt")
    old_tip = rev_parse_head(first.path)
    real_reset = verify.reset_branch_if_tip
    rival: dict[str, str] = {}

    def move_then_reset(repo, name, revision, expected_tip):
        git(first.path, "commit", "--allow-empty", "-q", "-m", "concurrent story move")
        rival["tip"] = rev_parse_head(first.path)
        real_reset(repo, name, revision, expected_tip)

    monkeypatch.setattr(verify, "reset_branch_if_tip", move_then_reset)

    with pytest.raises(verify.GitError, match="update-ref"):
        open_unit_workspace(*args)

    assert git(project.project, "rev-parse", first.branch) == rival["tip"]
    assert git(project.project, "rev-parse", f"attempt-preserve/test-run-{old_tip[:8]}") == old_tip
    assert first.path.is_dir()


def test_story_remount_rejects_branch_move_after_reset_before_checkout(project, monkeypatch):
    """The second race window cannot smuggle a rival tip into the replacement."""
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    git(first.path, "commit", "--allow-empty", "-q", "-m", "abandoned story attempt")
    old_tip = rev_parse_head(first.path)
    pinned = rev_parse_head(project.project)
    real_add = verify.worktree_add

    def move_then_add(repo, path, branch, base=None, *, create=True):
        if not create:
            git(repo, "update-ref", f"refs/heads/{branch}", old_tip, pinned)
        real_add(repo, path, branch, base, create=create)

    monkeypatch.setattr(verify, "worktree_add", move_then_add)

    with pytest.raises(verify.GitError, match="moved after reclaim reset"):
        open_unit_workspace(*args)

    assert git(project.project, "rev-parse", first.branch) == old_tip
    assert not first.path.exists()


def test_story_remount_does_not_reread_head_after_tip_validation(project, monkeypatch):
    """A final moving HEAD read cannot replace the already-validated baseline.

    Ablation: restore ``baseline = rev_parse_head(wt)`` and the injected rival
    move lands between validation and that read, returning the rival as baseline.

    Only reads of the MOUNTED checkout count: the orphan reclaim legitimately reads
    the first mount's HEAD (at the same path) before ``worktree_add`` to park its
    uncommitted state, so the spy arms itself on the mount call.
    """
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    args = (project.project, project, "test-run", "1-1-a", "main", "story", run_dir)
    first = open_unit_workspace(*args)
    git(first.path, "commit", "--allow-empty", "-q", "-m", "abandoned story attempt")
    old_tip = rev_parse_head(first.path)
    pinned = rev_parse_head(project.project)
    real_head = verify.rev_parse_head
    real_add = verify.worktree_add
    reads = 0
    mounted = False

    def arm_on_mount(*a, **k):
        nonlocal mounted
        real_add(*a, **k)
        mounted = True

    def move_on_redundant_head_read(repo):
        nonlocal reads
        if mounted and Path(repo).resolve() == first.path.resolve():
            reads += 1
            if reads == 2:
                git(project.project, "update-ref", f"refs/heads/{first.branch}", old_tip, pinned)
        return real_head(repo)

    monkeypatch.setattr(verify, "worktree_add", arm_on_mount)
    monkeypatch.setattr(verify, "rev_parse_head", move_on_redundant_head_read)

    second = open_unit_workspace(*args)

    assert reads == 1
    assert second.baseline == pinned


def test_restart_discard_retains_shared_run_branch_history(project):
    """Restart teardown frees the mount without deleting a cumulative run ref."""
    from bmad_loop.workspace import open_unit_workspace

    engine, _ = make_engine(project, [], policy=wt_policy(branch_per="run"))
    args = (
        project.project,
        project,
        "test-run",
        "1-1-a",
        "main",
        "run",
        engine.run_dir,
    )
    first = open_unit_workspace(*args)
    (first.path / "landed-before-restart.txt").write_text("retained\n")
    git(first.path, "add", "landed-before-restart.txt")
    git(first.path, "commit", "-q", "-m", "landed before restart")
    landed_tip = rev_parse_head(first.path)
    task = StoryTask(
        "1-1-a",
        1,
        worktree_path=str(first.path),
        branch=first.branch,
        baseline_commit=first.baseline,
    )

    engine._discard_unit_for_restart(task)
    second = open_unit_workspace(*args)

    assert rev_parse_head(second.path) == landed_tip
    assert (second.path / "landed-before-restart.txt").read_text() == "retained\n"


def test_story_remount_bad_base_fails_before_discard(project):
    """An unresolvable requested base leaves the existing story workspace intact."""
    from bmad_loop.workspace import open_unit_workspace

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    first = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", run_dir
    )
    tip = rev_parse_head(first.path)

    with pytest.raises(verify.GitError, match="missing-base"):
        open_unit_workspace(
            project.project,
            project,
            "test-run",
            "1-1-a",
            "missing-base",
            "story",
            run_dir,
        )

    assert rev_parse_head(first.path) == tip
    assert first.path.is_dir()


def test_worktree_spec_approval_pause_resumes_in_same_worktree(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    gated = Policy(
        gates=GatesPolicy(mode="per-story-spec-approval"),
        notify=QUIET,
        scm=ScmPolicy(isolation="worktree"),
    )
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a")], policy=gated)
    summary = engine.run()

    assert summary.paused
    saved = load_state(engine.run_dir)
    task = saved.tasks["1-1-a"]
    assert task.phase == Phase.DEV_VERIFY and task.worktree_path and task.branch
    # the worktree stays mounted across the pause so resume can review in it
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert len(worktree_list(project.project)) == 2

    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    resumed, adapter = resume_engine(
        project, engine, [wt_review_effect(project, "1-1-a", clean=True)], policy=in_place
    )
    summary2 = resumed.run()

    assert summary2.done == 1
    assert [s.role for s in adapter.sessions] == ["review"]
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert worktree_clean(project.project)


@pytest.mark.parametrize("role", ["dev", "review"])
def test_isolation_flip_replays_recorded_session_in_mount_and_lands_it(project, monkeypatch, role):
    """Completed dev/review results retain their recorded workspace through merge.

    Ablation: gate the recorded-result reopen on live isolation and each row writes
    the continuation marker in main directly, leaving no unit merge evidence.
    """
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    engine.state.target_branch = "main"
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    phase = Phase.DEV_RUNNING if role == "dev" else Phase.REVIEW_RUNNING
    task = StoryTask(
        "1-1-a",
        1,
        phase=phase,
        attempt=1,
        review_cycle=1,
        baseline_commit=unit.baseline,
        worktree_path=str(unit.path),
        branch=unit.branch,
    )
    task.record_session(
        SessionRecord(
            task_id=f"1-1-a-{role}-1",
            role=role,
            status="completed",
            result_json={"workflow": f"recorded-{role}"},
        )
    )
    engine.state.tasks[task.story_key] = task
    observed: list[Path] = []

    def continue_in_recorded_workspace(*_args, **_kwargs):
        observed.append(engine.workspace.root)
        marker = engine.workspace.root / f"continued-{role}.txt"
        marker.write_text(f"{role}\n", encoding="utf-8")
        git(engine.workspace.root, "add", marker.name)
        git(engine.workspace.root, "commit", "-q", "-m", f"continue {role}")
        task.phase = Phase.DONE

    target = "_drive_story" if role == "dev" else "_review_and_commit"
    monkeypatch.setattr(engine, target, continue_in_recorded_workspace)

    engine._finish_inflight()

    assert observed == [unit.path]
    assert (project.project / f"continued-{role}.txt").read_text(encoding="utf-8") == f"{role}\n"
    assert "unit-merged" in journal_kinds(engine)
    assert "isolation-flip-orphaned-worktree" not in journal_kinds(engine)
    assert not unit.path.exists()


def test_isolation_flip_finishes_mounted_defer_before_teardown(project):
    """A persisted defer decision is completed where its rejected work lives."""
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none", keep_failed=False),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    engine.state.target_branch = "main"
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.DEV_VERIFY,
        baseline_commit=unit.baseline,
        worktree_path=str(unit.path),
        branch=unit.branch,
        defer_reason="accepted rejection",
    )
    engine.state.tasks[task.story_key] = task
    rejected = unit.path / "rejected-work.txt"
    rejected.write_text("preserve in failed patch\n", encoding="utf-8")

    engine._finish_inflight()

    assert task.phase == Phase.DEFERRED
    assert "resume-defer" in journal_kinds(engine)
    assert "isolation-flip-orphaned-worktree" not in journal_kinds(engine)
    assert not unit.path.exists()
    patch = engine.run_dir / "failed" / "1-1-a" / "changes.patch"
    assert "rejected-work.txt" in patch.read_text(encoding="utf-8")
    assert "preserve in failed patch" in patch.read_text(encoding="utf-8")


def test_isolation_flip_missing_mount_escalates_before_continuation(project, monkeypatch):
    """Missing recorded ownership never falls back to a continuation in main.

    Ablation: select reopening from live isolation and the finalizer spy runs in the
    main checkout instead of the task escalating.
    """
    from bmad_loop.engine import RunPaused

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    engine, _ = make_engine(project, [], policy=in_place)
    engine.state.target_branch = "main"
    task = StoryTask(
        "1-1-a",
        1,
        phase=Phase.COMMITTING,
        worktree_path=str(engine.run_dir / "worktrees" / "gone"),
        branch="bmad-loop/test-run/1-1-a",
    )
    engine.state.tasks[task.story_key] = task
    finalized: list[Path] = []
    monkeypatch.setattr(
        engine, "_finalize_commit_phase", lambda _task: finalized.append(engine.workspace.root)
    )

    with pytest.raises(RunPaused, match="is gone"):
        engine._finish_inflight()

    assert finalized == []
    assert task.phase == Phase.ESCALATED
    assert engine.workspace.root == project.project


def test_worktree_crash_restart_discards_stale_worktree(project):
    """A unit interrupted before the spec gate is restarted fresh: the stale
    worktree is discarded and a new one mounted, not stacked on top."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a")])
    # simulate an interrupted unit left mid-flight (DEV_RUNNING, worktree mounted)
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1)
    engine.state.tasks["1-1-a"] = task
    task.phase = Phase.DEV_RUNNING
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.baseline_commit = unit.baseline
    engine._save()

    # resume with a full dev+review script → restart should succeed
    resumed, adapter = resume_engine(
        project,
        engine,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    summary = resumed.run()

    assert summary.done == 1
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_worktree_resume_committing_finishes_and_merges(project):
    """#115, isolated flavor: a unit persisted at COMMITTING (gate+advance save
    landed, DONE save did not) is finished inside its still-mounted worktree
    and merged back — not discarded as a stale worktree by resume-restart."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    # the attempt committed its work inside the unit (only the work file —
    # the sprint board is the orchestrator's dev-time write, still uncommitted)
    src = unit.path / "src.txt"
    src.write_text(src.read_text() + "change for 1-1-a\n")
    git(unit.path, "add", "src.txt")
    git(unit.path, "commit", "-q", "-m", "attempt work for 1-1-a")
    wt = project.rebased(unit.path)
    sp = wt.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "done", unit.baseline)
    set_sprint(wt, "1-1-a", "done")

    task = StoryTask("1-1-a", 1, phase=Phase.COMMITTING, attempt=1)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.baseline_commit = unit.baseline
    task.spec_file = str(sp)
    task.record_session(
        SessionRecord(
            task_id="1-1-a-dev-1",
            role="dev",
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": "1-1-a",
                "spec_file": str(sp),
                "baseline_commit": unit.baseline,
                "escalations": [],
                "followup_review_recommended": False,
            },
        )
    )
    engine.state.tasks["1-1-a"] = task
    engine._save()

    in_place = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        scm=ScmPolicy(isolation="none"),
    )
    resumed, adapter = resume_engine(project, engine, policy=in_place)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed
    assert adapter.sessions == []  # commit finished from persisted state alone
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert worktree_clean(project.project)
    kinds = journal_kinds(resumed)
    assert "resume-commit" in kinds and "unit-merged" in kinds
    assert "resume-restart" not in kinds


# ----------------------------------------------------------------- regression guard


def test_isolation_none_leaves_no_worktrees(project):
    """The default (isolation=none) path must not create branches/worktrees."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=Policy(gates=GatesPolicy(mode="none"), notify=QUIET),  # isolation defaults to none
    )
    summary = engine.run()
    assert summary.done == 1
    assert engine.state.target_branch == ""  # never resolved in none mode
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert "worktree-opened" not in journal_kinds(engine)


# ----------------------------------------------------------------- new guards (review hardening)


def test_detached_head_pauses_instead_of_landing_on_unreferenced_commit(project):
    """isolation=worktree with no configured target on a detached HEAD has no
    branch to merge into; the run must pause rather than commit onto a nameless
    detached HEAD that the next checkout would orphan."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    git(project.project, "checkout", "--detach")
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    summary = engine.run()
    assert summary.paused
    assert "detached HEAD" in (engine.state.paused_reason or "")
    # nothing was isolated into a worktree
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_commit_message_template_applied(project):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(commit_message_template="feat({story_key}): via {run_id}"),
    )
    summary = engine.run()
    assert summary.done == 1
    # the story's commit message (not the merge commit) used the template
    log = git(project.project, "log", "--format=%s")
    assert "feat(1-1-a): via test-run" in log
    assert "implemented" not in log  # built-in default was not used


def test_commit_message_template_story_title(project):
    """{story_title} renders the spec's `title:` frontmatter — where a bmad-loop
    spec's title actually lives — with the "Story <id>:" label dropped; a
    template without the placeholder never pays the spec read."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    review = wt_review_effect(project, "1-1-a", clean=True)

    def review_with_title(spec):
        # the review pass is the spec's last writer, so the title the commit-time
        # read sees must be stamped after it
        result = review(spec)
        sp = project.rebased(spec.cwd).implementation_artifacts / "spec-1-1-a.md"
        sp.write_text(
            sp.read_text().replace("title: 'test'", "title: 'Story 1.1: Wire the Frobnicator'")
        )
        return result

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), review_with_title],
        policy=wt_policy(commit_message_template="chore(bmad): {story_key}\n\n{story_title}"),
    )
    summary = engine.run()
    assert summary.done == 1
    log = git(project.project, "log", "--format=%B")
    assert "chore(bmad): 1-1-a" in log
    assert "Wire the Frobnicator" in log
    assert "Story 1.1:" not in log  # the label would just repeat the key


@pytest.mark.parametrize(
    ("rewrite", "expected_subject"),
    [
        pytest.param(
            lambda text: text.replace("title: 'test'", 'title: "Wire\\0the Frobnicator"'),
            "Wire the Frobnicator",
            id="nul",
        ),
        pytest.param(
            lambda text: text.replace("title: 'test'", 'title: "Wire\\uD800the Frobnicator"'),
            "Wire the Frobnicator",
            id="surrogate",
        ),
        pytest.param(
            lambda text: text.replace("title: 'test'\n", "") + "\n# Heading Sourced\n",
            "Heading Sourced",
            id="h1",
        ),
        pytest.param(
            lambda text: text.replace("title: 'test'\n", ""),
            "1-1-a",
            id="key",
        ),
    ],
)
def test_commit_message_template_story_title_renders_a_committable_subject(
    project, rewrite, expected_subject
):
    """`{story_title}` always renders a subject `git commit -m` can take, and
    the run commits rather than wedging mid-COMMITTING.

    - nul: a NUL in the title reaches `git commit -m` as an argv element, where
      `subprocess.run` raises a bare ValueError. `_run_git` translates
      TimeoutExpired/UnicodeDecodeError/OSError but not that, so it would escape
      as itself into `_finalize_commit_phase`'s `except BaseException`, which
      restores and re-raises — crashing the run with the task already persisted
      as COMMITTING, so every later resume re-renders the same title and
      re-crashes. No exotic file bytes are needed to get there: `title: "\\0"` is
      an ordinary double-quoted YAML scalar.
      Ablation target: drop the `_TITLE_CONTROL_RE` substitution and [nul] fails
      with `ValueError: embedded null byte` instead of committing.
    - surrogate: the other unspawnable class, and the one a C0/DEL-only filter
      misses. A lone surrogate has no UTF-8 encoding, so `subprocess.run` raises
      UnicodeEncodeError while encoding the argv — a ValueError, but *not* the
      UnicodeDecodeError `_run_git` translates, so it wedges the run exactly as
      an embedded NUL does. `title: "\\uD800"` is an ordinary YAML escape and
      PyYAML hands the unpaired code point straight back.
      Ablation target: drop `\\ud800-\\udfff` from `_TITLE_CONTROL_RE` and
      [surrogate] fails with `UnicodeEncodeError: surrogates not allowed`
      instead of committing.
    - h1: a spec written without a `title:` — i.e. not from this project's
      template — still yields a title from a first markdown H1.
    - key: neither a `title:` nor an H1 → the placeholder renders the story key,
      never an empty string."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    review = wt_review_effect(project, "1-1-a", clean=True)

    def review_rewriting_title(spec):
        # the review pass is the spec's last writer, so the title the commit-time
        # read sees must be stamped after it
        result = review(spec)
        sp = project.rebased(spec.cwd).implementation_artifacts / "spec-1-1-a.md"
        sp.write_text(rewrite(sp.read_text()))
        return result

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), review_rewriting_title],
        policy=wt_policy(commit_message_template="chore(bmad): {story_title}"),
    )
    summary = engine.run()
    assert summary.done == 1  # committed rather than wedged mid-COMMITTING
    assert f"chore(bmad): {expected_subject}" in git(project.project, "log", "--format=%s")


def test_story_title_undecodable_spec_falls_back_to_key(project):
    """A spec that is no longer valid UTF-8 takes the same fallback as an
    unreadable one. Unit-level because the whole-file decode failure is masked
    upstream on the normal path (read_frontmatter degrades it to a retry) but
    live on the resume-into-COMMITTING arm, which renders the message without
    re-reading frontmatter first."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_bytes(b"---\nstatus: done\n---\n\n# Story 1.1: caf\xe9 latte\n")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == "1-1-a"


@pytest.mark.parametrize(
    ("indent", "expected"),
    [
        ("", "Indented Heading"),
        ("   ", "Indented Heading"),  # CommonMark allows up to three
        ("    ", "1-1-a"),  # a fourth space is an indented code block, not an H1
    ],
)
def test_story_title_h1_indent_bound(project, indent, expected):
    """The H1 fallback follows CommonMark's indentation rule, so a heading a
    hand-authored spec indented still yields a title instead of silently
    degrading to the story key — while a code block at four spaces stays a code
    block."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text(f"---\nstatus: done\n---\n\n{indent}# Indented Heading\n")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# Wire the Frobnicator", "Wire the Frobnicator"),
        # `#` may be followed by a tab as well as a space...
        ("#\tWire the Frobnicator", "Wire the Frobnicator"),
        # ...but by something else it is not a heading at all, and two hashes
        # are an H2. Both fall back rather than yielding a title.
        ("#Wire the Frobnicator", "1-1-a"),
        ("## Wire the Frobnicator", "1-1-a"),
        # A closing hash run is syntax, not title. This is the only one of these
        # that would otherwise render a WRONG subject rather than fall back.
        ("# Wire the Frobnicator ###", "Wire the Frobnicator"),
        ("# Wire the Frobnicator #", "Wire the Frobnicator"),
        # ...and it takes whitespace to make one, so a hash fused to the last
        # word stays part of the title.
        ("# Wire it in C#", "Wire it in C#"),
        # Setext is a valid CommonMark H1 and is refused ON PURPOSE: accepting it
        # would make any prose line above a `===` divider the commit subject,
        # trading a safe fallback for a confidently wrong title.
        ("Wire the Frobnicator\n===", "1-1-a"),
        ("Some ordinary prose\n=====", "1-1-a"),
    ],
)
def test_story_title_h1_atx_forms(project, body, expected):
    """Which H1 spellings the fallback honors, and which it declines. The
    declines are the load-bearing half: each is a documented narrowing, not an
    oversight, so a later "conformance" patch has to argue with these cases."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text(f"---\nstatus: done\n---\n\n{body}\n")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == expected


@pytest.mark.parametrize(
    ("fence", "content"),
    [
        # The shape that makes this common: any fenced snippet whose first line
        # is a comment. A spec showing setup steps before its heading is
        # ordinary, and `#` opens a comment in sh, python, yaml, toml, ruby...
        ("```bash", "# Install the dependencies"),
        ("```python", "# TODO: wire this up"),
        # ...and the documentation-flavored shape, where the fenced heading is
        # a deliberate example of the very syntax being scanned for.
        ("````markdown", "# Example Heading"),
        # Tildes open a fence too, and a fence may be indented up to three.
        ("~~~yaml", "# generated - do not edit"),
        ("   ```sh", "# nested under a list item"),
    ],
)
def test_story_title_h1_ignores_fenced_blocks(project, fence, content):
    """A `#` line inside a fenced block is a comment or an example, not this
    spec's heading — CommonMark agrees the first H1 here is the one after the
    fence. Getting this wrong is the bad kind of wrong: it renders a
    confidently incorrect commit subject rather than falling back to the key."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    close = fence.lstrip(" ")[: 4 if fence.lstrip(" ").startswith("````") else 3]
    spec.write_text(
        f"---\nstatus: done\n---\n\n{fence}\n{content}\n{close}\n\n# Wire the Frobnicator\n"
    )
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == "Wire the Frobnicator"


@pytest.mark.parametrize(
    "body",
    [
        # A shorter run of the same character does not close a longer fence —
        # this is why a ```` block may quote ``` at all.
        "````markdown\n```\n# Fenced Heading\n```\n````\n\n# Wire the Frobnicator\n",
        # ...and neither does a run of the *other* fence character.
        "```markdown\n~~~\n# Fenced Heading\n~~~\n```\n\n# Wire the Frobnicator\n",
        # A closing run must have nothing but whitespace after it, so a fence
        # line carrying an info string is an opener, never a close.
        "~~~\n# Fenced Heading\n~~~ still-open\n~~~\n\n# Wire the Frobnicator\n",
    ],
)
def test_story_title_h1_nested_fence_does_not_close_early(project, body):
    """The closing rule is same-character, at-least-as-long, nothing after it.
    Relax any of those three and an inner fence ends the block early, putting a
    fenced `# ...` back in scope as the title — which is the whole bug."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text(f"---\nstatus: done\n---\n\n{body}")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == "Wire the Frobnicator"


def test_story_title_h1_unclosed_fence_falls_back(project):
    """An unclosed fence swallows the rest of the file, so there is no heading
    left to find and the story key is the answer. Pinned because the tempting
    "reset at EOF" repair would resurrect exactly the comment-as-title bug this
    scan exists to prevent."""
    engine, _ = make_engine(project, [])
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("---\nstatus: done\n---\n\n```bash\n# Install the dependencies\n")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(spec)

    assert engine._story_title(task) == "1-1-a"


def test_render_commit_template_without_placeholder_skips_the_spec_read(project, monkeypatch):
    """A template that never names {story_title} must not pay the spec read —
    the claim the policy docs and CHANGELOG both make. Pinned by making the read
    itself fatal, so the assertion cannot pass just because the title happened to
    go unused."""
    engine, _ = make_engine(project, [])
    monkeypatch.setattr(
        Engine, "_story_title", lambda self, task: pytest.fail("spec read for a template without")
    )
    engine.policy = wt_policy(commit_message_template="chore(bmad): {story_key}")
    task = StoryTask(story_key="1-1-a", epic=1)
    task.spec_file = str(project.implementation_artifacts / "spec-1-1-a.md")

    assert engine._render_commit_template(task) == "chore(bmad): 1-1-a"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # A story id is a dash/dot composite here, so the label strip must survive
        # every shape this project actually issues...
        ("Story 1.1: Wire the Frobnicator", "Wire the Frobnicator"),
        ("Story 3-2: Dash composite", "Dash composite"),
        ("Story 1-1-a: Trailing letter", "Trailing letter"),
        ("story 1.1: lowercased label", "lowercased label"),
        # ...while never eating a real title that merely opens with "Story".
        # The label must start at a DIGIT: `\S+` would strip "Points:" here, and
        # `\d+\.\d+` would stop matching the dash composites above.
        ("Story Points: Add estimates", "Story Points: Add estimates"),
        ("Storybook: Add a knob", "Storybook: Add a knob"),
        ("  Plain title  ", "Plain title"),
        # YAML hands back whatever an unquoted scalar looked like. A blank
        # `title:` is None and must fall back; a bool is a typo, not a title; a
        # number still beats rendering the bare story key.
        (None, ""),
        ("", ""),
        ("Story 1.1:", ""),
        (True, ""),
        (1.1, "1.1"),
        # Control characters are neutralized, not passed through: a NUL reaching
        # `git commit -m` argv raises a bare ValueError out of subprocess, which
        # _run_git does not translate — it would crash a task already persisted
        # as COMMITTING and wedge every resume. `title: "\0"` is plain YAML.
        ("\x00", ""),
        ("Wire the\x00Frobnicator", "Wire the Frobnicator"),
        ("Story 1.1:\x00Wire it", "Wire it"),
        ("Story\x001.1: Split label", "Split label"),
        # Lone surrogates go with them: `title: "\uD800"` is the same ordinary
        # YAML escape, and one in the argv raises UnicodeEncodeError out of
        # subprocess — a ValueError _run_git does not translate either.
        ("\ud800", ""),
        ("Wire\ud800the Frobnicator", "Wire the Frobnicator"),
        ("Story 1.1:\udfffWire it", "Wire it"),
        ("Two\nlines", "Two lines"),
        ("Tabbed\ttitle", "Tabbed title"),
        ("Collapse   the    runs", "Collapse the runs"),
    ],
)
def test_story_label_stripped_cases(raw, expected):
    """The label strip sits between two wrong answers: too loose eats the title,
    too tight stops matching this project's ids. Pinned per-case rather than
    derived, so a regex retune has to restate its intent here."""
    assert _story_label_stripped(raw) == expected


@pytest.mark.parametrize(
    ("raw", "story_key", "expected"),
    [
        # stories.ID_RE admits alphabetic ids ("auth", "oauth-setup"), which the
        # digit-led heuristic cannot recognize — so for the id we actually hold,
        # match it exactly rather than guessing its shape.
        ("Story auth: Add login", "auth", "Add login"),
        ("Story oauth-setup: Wire the callback", "oauth-setup", "Wire the callback"),
        ("story AUTH: case folds", "auth", "case folds"),
        # The exact match is an ADDITION to the heuristic, never a replacement:
        # a sprint spec labels itself "Story 1.1:" while its key is "1-1-a", so
        # keying only off the task id would stop stripping the common case.
        ("Story 1.1: Wire the Frobnicator", "1-1-a", "Wire the Frobnicator"),
        # ...and it must not turn into a licence to eat real titles: a title
        # whose first word merely follows "Story" is not this task's id.
        ("Story Points: Add estimates", "auth", "Story Points: Add estimates"),
        ("Story authentication: Add login", "auth", "Story authentication: Add login"),
        # A key carrying regex metacharacters is matched literally, not compiled.
        ("Story a.b: Escaped", "a.b", "Escaped"),
        ("Story axb: Escaped", "a.b", "Story axb: Escaped"),
    ],
)
def test_story_label_stripped_matches_the_task_id(raw, story_key, expected):
    """Stories mode inherits this renderer and issues alphabetic ids, which the
    digit-led pattern cannot match. Where the task's own id is known it is the
    ground truth; the heuristic stays for the labels that do not repeat the key
    verbatim."""
    assert _story_label_stripped(raw, story_key) == expected


# ------------------------------------------------ per_worktree engine plugin


def _write_stub_plugin(
    project, name, *, ready=_OK, setup=_OK, teardown=_OK, seed_globs=None, post_story=None
):
    """A project-local *declarative* plugin whose lifecycle hooks are shell stubs
    (no real Unity) — proving a generic data-only plugin can gate the engine's
    per_worktree flow. A blocking hook's non-zero exit vetoes (defers) the unit.
    Commands are TOML literal strings, so they may embed double quotes but not
    single quotes. No [python], but its hooks are an executable surface, so it runs
    only under an operator grant (#497): returns the `GrantSet` to hand the engine."""
    plug_dir = project.project / ".bmad-loop" / "plugins" / name
    plug_dir.mkdir(parents=True)
    lines = ["[plugin]", f'name = "{name}"', "api_version = 1"]
    if seed_globs:
        globs = ", ".join(f'"{g}"' for g in seed_globs)
        lines.append(f"seed_globs = [{globs}]")
    lines += [
        "[hooks.pre_worktree_setup]",
        f"cmd = '{setup}'",
        "blocking = true",
        "[hooks.pre_ready_gate]",
        f"cmd = '{ready}'",
        "blocking = true",
        "[hooks.pre_worktree_teardown]",
        f"cmd = '{teardown}'",
    ]
    if post_story is not None:
        lines += ["[hooks.post_story]", f"cmd = '{post_story}'"]
    (plug_dir / "plugin.toml").write_text("\n".join(lines) + "\n")
    return grant_plugin(project.project, name)


def _pw_policy(**gates):
    return Policy(
        gates=GatesPolicy(mode=gates.get("mode", "none")),
        notify=QUIET,
        scm=ScmPolicy(isolation="worktree"),
    )


def _hook_stages(engine):
    """The stages of every plugin-hook the bus journaled, in order."""
    return [e.get("stage") for e in engine.journal.entries() if e["kind"] == "plugin-hook"]


def test_per_worktree_setup_then_gate_then_teardown_and_seed(project):
    """Happy path: the worktree is seeded, the setup hook runs, the ready gate
    waits (and only passes because setup ran first), the agent runs, teardown
    fires. Ordering is proven by the gate depending on a setup marker."""
    # The MCP-generated skill tree really is gitignored in a per_worktree project
    # (docs/game-engine-mcp-guide.md), and this fixture has to say so itself: until #384 the
    # git-add shield wrote its patterns into the repo-wide `.git/info/exclude`, so
    # the untracked dir below was hidden in the MAIN checkout too and the pre-merge
    # cleanliness gate never saw it. The shield is per-worktree now, so the gitignore
    # line below is what keeps the dir out of `verify.dirty_paths` entirely — the gate
    # never sees it. (Since #460 an untracked file the operator leaves in their own
    # checkout is tolerated at merge rather than blocking it, so this fixture no longer
    # depends on that refusal either way.) Committed before the dir exists.
    gitignore = project.project / ".gitignore"
    gitignore.write_text(gitignore.read_text() + ".claude/skills/\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # a gitignored MCP skill dir present in the main repo (untracked) to be seeded
    skill = project.project / ".claude" / "skills" / "gameobject-create"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("tool", encoding="utf-8")
    # setup asserts the seed reached its cwd (the worktree) before marking ready;
    # the gate fails unless that marker exists -> proves seed+setup precede the gate.
    grants = _write_stub_plugin(
        project,
        "stub",
        setup=_seeded_then_touch(".claude/skills/gameobject-create/SKILL.md", "setup-done"),
        ready=_exists_run("setup-done"),
        teardown=_touch_run("teardown-done"),
        seed_globs=[".claude/skills/*"],
    )
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_pw_policy(),
        plugin_grants=grants,
    )
    summary = engine.run()

    assert summary.done == 1
    assert (engine.run_dir / "setup-done").is_file()
    assert (engine.run_dir / "teardown-done").is_file()
    # setup gated the ready gate gated teardown, in order, all via the bus
    stages = _hook_stages(engine)
    assert "pre_worktree_setup" in stages
    assert stages.index("pre_worktree_setup") < stages.index("pre_ready_gate")
    assert stages.index("pre_ready_gate") < stages.index("pre_worktree_teardown")
    # the dev + review sessions actually ran (gate let them through)
    assert [s.role for s in adapter.sessions] == ["dev", "review"]


def test_ungranted_project_seeds_never_reach_the_worktree(project):
    """#497: the same stub plugin, never granted, is inert — its seed_globs never
    copy the main repo's gitignored skill tree into the unit worktree, and its
    hooks never run. The happy-path test above is the granted control."""
    gitignore = project.project / ".gitignore"
    gitignore.write_text(gitignore.read_text() + ".claude/skills/\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    skill = project.project / ".claude" / "skills" / "gameobject-create"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("tool", encoding="utf-8")
    _write_stub_plugin(project, "stub", seed_globs=[".claude/skills/*"])  # grant withheld
    seeded: list[bool] = []
    dev = wt_dev_effect(project, "1-1-a")

    def observing_dev(spec):
        cwd = session_checkout_root(project, spec.cwd)
        seeded.append((cwd / ".claude" / "skills" / "gameobject-create" / "SKILL.md").exists())
        return dev(spec)

    engine, _ = make_engine(
        project,
        [observing_dev, wt_review_effect(project, "1-1-a", clean=True)],
        policy=_pw_policy(),
    )
    summary = engine.run()

    assert summary.done == 1
    assert seeded == [False]  # the dev session ran in an unseeded worktree
    assert _hook_stages(engine) == []


def test_per_worktree_setup_failure_defers_and_skips_session(project):
    """A setup failure (Editor wouldn't launch) vetoes -> defers the unit, never
    starts a session, still tears down best-effort, and closes the (empty) worktree."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    grants = _write_stub_plugin(
        project,
        "stub",
        setup="exit 3",
        teardown=_touch_run("teardown-done"),
    )
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_pw_policy(),
        plugin_grants=grants,
    )
    summary = engine.run()

    assert summary.deferred == 1 and summary.done == 0 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    assert "pre_worktree_setup" in task.defer_reason  # the setup-stage veto deferred it
    assert adapter.sessions == []  # gate/setup ran before any dev session
    kinds = journal_kinds(engine)
    assert "plugin-veto" in kinds and "story-deferred" in kinds
    # the ready gate never ran (setup vetoed first)
    assert "pre_ready_gate" not in _hook_stages(engine)
    # teardown still ran; the deferred unit's worktree is kept (keep_failed default)
    # for inspection, exactly like any other deferral.
    assert (engine.run_dir / "teardown-done").is_file()
    assert len(worktree_list(project.project)) == 2


def test_per_worktree_ready_gate_failure_defers(project):
    """Setup succeeds but the Editor never reports ready -> defer + teardown."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    grants = _write_stub_plugin(
        project,
        "stub",
        ready="exit 1",
        teardown=_touch_run("teardown-done"),
    )
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a")],
        policy=_pw_policy(),
        plugin_grants=grants,
    )
    summary = engine.run()

    assert summary.deferred == 1 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    assert "pre_ready_gate" in task.defer_reason  # the ready-stage veto deferred it
    assert adapter.sessions == []
    stages = _hook_stages(engine)
    assert "pre_worktree_setup" in stages and "pre_ready_gate" in stages
    assert (engine.run_dir / "teardown-done").is_file()


def test_per_worktree_teardown_runs_on_pause(project):
    """A spec-approval pause leaves the worktree mounted, but the teardown hook is
    still fired (teardown runs in the finally, even as RunPaused unwinds)."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    grants = _write_stub_plugin(
        project,
        "stub",
        teardown=_touch_run("teardown-done"),
    )
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a")],
        policy=_pw_policy(mode="per-story-spec-approval"),
        plugin_grants=grants,
    )
    summary = engine.run()

    assert summary.paused
    # the worktree stays up for resume, but teardown fired
    assert len(worktree_list(project.project)) == 2
    assert (engine.run_dir / "teardown-done").is_file()
    assert "pre_worktree_teardown" in _hook_stages(engine)


def test_post_story_hook_runs_from_repo_root_after_worktree_teardown(project):
    """#779: post_story fires after the unit merged and its worktree was removed.
    The declarative hook used to get that deleted path as cwd, so subprocess
    raised before the shell started and only `plugin-hook-error` was journalled.
    It now runs from the project root; the marker records the cwd it ran in."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    marker = "post-story-cwd"
    record = f'cd > "{_RUN}\\{marker}"' if sys.platform == "win32" else f'pwd > "{_RUN}/{marker}"'
    grants = _write_stub_plugin(project, "stub", post_story=record)
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_pw_policy(),
        plugin_grants=grants,
    )
    summary = engine.run()

    assert summary.done == 1
    assert len(worktree_list(project.project)) == 1  # the unit's worktree is gone
    assert "plugin-hook-error" not in journal_kinds(engine)
    ran_in = (engine.run_dir / marker).read_text().strip()
    assert Path(ran_in).samefile(project.repo_root)


def _leaking_dev_effect(project, story_key, *, leak_name, in_branch_set):
    """A dev effect that does the normal worktree work AND simulates a per_worktree
    Unity Editor leaking an asset write into the *main* checkout before merge.
    When in_branch_set the branch also commits `leak_name` (so the leaked main-tree
    copy collides with an incoming file — the recoverable case); otherwise the leak
    is stray work the merge does not introduce."""
    base = wt_dev_effect(project, story_key)

    def effect(spec):
        if in_branch_set:
            (spec.cwd / leak_name).write_text(f"branch content for {story_key}\n")
        result = base(spec)
        # the competing main-repo Editor writes the asset into the main checkout
        (project.project / leak_name).write_text("editor leaked\n")
        return result

    return effect


def test_merge_auto_recovers_editor_dirtied_target(project):
    """A unit whose own incoming file was leaked (untracked) into the main checkout
    by a per_worktree Editor merges successfully after auto-clean, journaling
    merge-target-cleaned."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            _leaking_dev_effect(project, "1-1-a", leak_name="Leak.cs", in_branch_set=True),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    # the branch's version of the leaked file landed on target
    assert (project.project / "Leak.cs").read_text() == "branch content for 1-1-a\n"
    assert worktree_clean(project.project)
    kinds = journal_kinds(engine)
    assert "merge-target-cleaned" in kinds and "unit-merged" in kinds
    cleaned = next(e for e in engine.journal.entries() if e["kind"] == "merge-target-cleaned")
    assert cleaned["paths"] == ["Leak.cs"]


def _operator_edit_dev_effect(project, story_key, *, rel_path, marker, stage):
    """A dev effect that does the normal worktree work AND appends `marker` to a
    TRACKED file in the *main* checkout that the branch never touches — the operator
    editing their own working copy mid-run. Appends rather than overwrites so the
    edit stays inert in whatever file it lands on.

    ``stage`` picks which half of #618's split the fixture grades, and callers must
    pass it deliberately: STAGED is the refusal (git can fold a staged stray into a
    fast-forwardable squash), UNSTAGED is the tolerance (an edit git holds only in
    the working tree can reach no merge commit at all). A caller that wants one and
    writes the other grades the opposite path and still goes green, which is how the
    pre-#618 version of this helper came to pin the wrong row.
    """
    base = wt_dev_effect(project, story_key)

    def effect(spec):
        result = base(spec)
        fp = project.project / rel_path
        fp.write_text(fp.read_text(encoding="utf-8") + marker, encoding="utf-8")
        if stage:
            git(project.project, "add", "--", rel_path)
        return result

    return effect


def _committed_versions(project, rel: str) -> list[str]:
    """Every committed version of `rel` reachable from HEAD, read out of git history.

    The working tree cannot answer "did this land in a commit?". A pathspec carry
    that swept an operator's edit into its own commit leaves the tree CLEAN and the
    file's bytes unchanged on disk — the substitution is invisible from there, and
    that invisibility is the whole hazard. `rev-list -- <rel>` names the commits that
    touched the path; `show <sha>:<rel>` reads the blob each one recorded.
    """
    shas = git(project.project, "rev-list", "HEAD", "--", rel).splitlines()
    return [git(project.project, "show", f"{sha}:{rel}") for sha in shas]


def test_merge_stray_dirt_escalates_with_clear_message(project):
    """Dirt in the main checkout that is NOT part of the branch's incoming files
    (possible real operator work) is never cleaned: the unit escalates and keeps its
    branch, with a message that names tracked dirt as the hazard and offers the two
    SAFE resolutions rather than blaming a Unity Editor and saying "clean them" (#460).

    Since #460 that refusal is scoped to dirt a merge could actually commit, and since
    #618 the axis is the index rather than trackedness — an unstaged tracked stray is
    inert and tolerated, like an untracked one
    (`test_merge_tolerates_untracked_stray_in_main_checkout`). So the stray here is an
    appended comment line in the repo's tracked `.gitignore`, STAGED by the effect:
    the branch never touches the file, and a trailing comment changes no ignore
    behavior."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # The target must really be tracked, or this test silently degrades into the
    # tolerated case it is no longer about. `git` raises on a nonzero rc.
    git(project.project, "ls-files", "--error-unmatch", ".gitignore")
    engine, _ = make_engine(
        project,
        [
            _operator_edit_dev_effect(
                project, "1-1-a", rel_path=".gitignore", marker="# operator edit\n", stage=True
            ),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.paused and summary.escalated == 1
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    # Each promise gets its own assertion so a failure names which one broke.
    # The two NEGATIVE assertions are the whole of #460's second complaint and must
    # not be "simplified" away by a later session: the old message asserted a Unity
    # Editor as the likely cause on every isolated merge — including repos with no
    # Unity anywhere — and told the operator to "clean" their own uncommitted work,
    # which is the exact verb (`unlink`) this guard performs on incoming strays.
    assert "Unity" not in reason
    assert "clean them" not in reason
    assert "could commit under the story's name" in reason
    assert "would fold them" not in reason
    assert "Commit, stash or revert" in reason  # the two SAFE resolutions, named
    assert_escalated_merge_remedy(reason)
    assert ".gitignore" in reason  # the inner GitError still names the exact path
    # The composed message says which half of the dirt actually blocks a merge. Note
    # the inner GitError carries "tracked" too, so this one does not by itself pin the
    # OUTER wording — the hazard-first assertion above is the one that does.
    assert "tracked" in reason
    # branch kept for manual merge; the operator's edit was left untouched
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert (project.project / ".gitignore").read_text().endswith("# operator edit\n")
    assert "merge-target-cleaned" not in journal_kinds(engine)


def test_merge_tolerates_untracked_stray_in_main_checkout(project):
    """#460's headline row. An untracked file the operator left in the MAIN
    checkout, unrelated to the run, no longer stops it: a merge writes only paths
    that differ between target and branch, and git never stages an untracked file
    into a merge or squash commit, so the file cannot be overwritten or swept in.
    Before #460 this exact run ended `done=0 paused=True escalated=1` — one stray
    `notes.txt` halted an unattended loop at its first story.

    The `merge-preflight-refused` assertion at the end is a GREEN-ABLATION record:
    no mutation of #623's code reddens it, because it asserts an absence on a path
    that never raises. It is here to stop a later change firing the corrective event
    unconditionally — pairing every tolerated stray with a refusal that did not
    happen — and its positive counterpart is
    `test_merge_shape_clash_journals_the_corrective_refusal`, which is the row that
    goes red if the event stops firing."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            _leaking_dev_effect(
                project, "1-1-a", leak_name="operator-notes.txt", in_branch_set=False
            ),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds and "story-escalated" not in kinds
    # tolerated, NOT cleaned: the guard skips the stray entirely rather than
    # deleting the operator file it just decided to let through.
    assert (project.project / "operator-notes.txt").read_text() == "editor leaked\n"
    assert "merge-target-cleaned" not in kinds
    # ...and walking past it is not silent. A merge that proceeded over operator dirt
    # leaves the same kind of trace as one that cleaned a leak, so an operator reading
    # the journal can see which of their files the run merged around.
    assert "merge-target-tolerated" in kinds
    tolerated = next(e for e in engine.journal.entries() if e["kind"] == "merge-target-tolerated")
    assert tolerated["paths"] == ["operator-notes.txt"]
    assert tolerated["story_key"] == "1-1-a"
    assert tolerated["branch"] == "bmad-loop/test-run/1-1-a"
    # ...and nothing corrects it, because nothing went wrong: the merge landed.
    assert "merge-preflight-refused" not in kinds


def _shape_clash_dev_effect(project, story_key, *, incoming_path, stray_path):
    """A dev effect whose branch commits `incoming_path` while an untracked stray
    lands at `stray_path` in the MAIN checkout. Neither path is a member of the
    other's set, so #460's tolerance walks past the stray — but the two collide
    STRUCTURALLY, so git refuses the merge at its own pre-flight. The two shapes are
    the ones pinned at the verify layer by
    `test_clean_incoming_collisions_shape_clash_stops_at_gits_own_preflight`."""
    base = wt_dev_effect(project, story_key)

    def effect(spec):
        incoming = spec.cwd / incoming_path
        incoming.parent.mkdir(parents=True, exist_ok=True)
        incoming.write_text(f"branch content for {story_key}\n")
        result = base(spec)
        stray = project.project / stray_path
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text("operator\n")
        return result

    return effect


@pytest.mark.parametrize(
    ("incoming_path", "stray_path"),
    [
        ("Assets/Leak.cs", "Assets"),  # untracked FILE where the merge needs a DIR
        ("notes", "notes/keep.txt"),  # untracked DIR where the merge needs a FILE
    ],
    ids=["file-where-dir-needed", "dir-where-file-needed"],
)
def test_merge_shape_clash_journals_the_corrective_refusal(project, incoming_path, stray_path):
    """#623. `merge-target-tolerated` is written from inside `clean_incoming_collisions`'s
    callback, strictly BEFORE `merge_branch` runs, so it can only ever record what the
    GUARD decided. A stray outside the incoming set by PATH can still clash with it by
    SHAPE, and git then refuses the merge over the very path that event called harmless
    — leaving the journal asserting the run tolerated something that in fact stopped it.

    The fix is corrective, not a rewrite: the pre-merge event stays (emitting it only on
    success would lose the trace in exactly the run worth debugging) and the pre-flight
    arm appends `merge-preflight-refused` carrying the same paths plus git's own text.
    Order is the whole claim — a reader scanning the journal top-down must meet the
    correction after the assertion it corrects, not before it.

    Real git, no monkeypatch: the wiring axis is
    `test_merge_failure_escalation_tells_a_preflight_refusal_from_a_conflict`, which
    injects the exception; this row proves the two shapes really do reach that arm.

    Ablation: delete the corrective `journal.append` from `merge_local` and both rows
    fail here while `test_merge_tolerates_untracked_stray_in_main_checkout` stays green
    — disjoint sets, which is what makes the negative pin there meaningful."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            _shape_clash_dev_effect(
                project, "1-1-a", incoming_path=incoming_path, stray_path=stray_path
            ),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    entries = engine.journal.entries()
    kinds = [e["kind"] for e in entries]
    # both land, and in the order that makes the second one a correction of the first
    assert kinds.index("merge-target-tolerated") < kinds.index("merge-preflight-refused")
    assert kinds.index("merge-preflight-refused") < kinds.index("story-escalated")
    tolerated = next(e for e in entries if e["kind"] == "merge-target-tolerated")
    refused = next(e for e in entries if e["kind"] == "merge-preflight-refused")
    assert tolerated["paths"] == [stray_path]  # the guard really did wave it through
    assert refused["tolerated"] == tolerated["paths"]  # same list, so they can be paired
    assert refused["story_key"] == tolerated["story_key"] == "1-1-a"
    assert refused["branch"] == tolerated["branch"] == "bmad-loop/test-run/1-1-a"
    # git's raw text rides along: it is the only thing that names WHICH path clashed,
    # and "refused before starting" pins that this came off the pre-flight arm rather
    # than the content-conflict one, which must never write this event.
    assert "refused before starting" in refused["error"]
    assert stray_path.split("/")[0] in refused["error"]
    # the operator's bytes and shape survive, and the branch is kept for manual merge
    stray = project.project / stray_path
    assert stray.is_file() and stray.read_text() == "operator\n"
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert "merge-target-cleaned" not in kinds


def test_merge_tolerates_unstaged_tracked_stray_in_main_checkout(project):
    """#618's headline row, and the engine-layer twin of
    `test_merge_stray_dirt_escalates_with_clear_message`: the SAME file, the SAME
    edit, differing only in whether git holds it in the index.

    Before #618 an unstaged tracked stray escalated the story and paused an
    unattended run. It should not: a merge writes only paths that differ between
    target and branch, and it commits only what is STAGED, so an edit living solely
    in the working tree can be neither overwritten by the merge nor written into its
    commit. Measured across both topologies and both strategies (#618).

    The history assertion is the half the working tree cannot make. `worktree_clean`
    is False here either way — the operator's edit is still uncommitted, which is the
    point — so "the bytes are still on disk" would pass just as well if a commit had
    also taken a copy of them. Reading every committed version of the path is what
    pins that no commit on the target branch carries the edit.

    The run must reach `done`, not merely avoid raising: `escalated == 0` and a DONE
    phase are what separate a tolerated stray from one that quietly deferred the unit.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # The target must really be tracked, or this row silently degrades into the
    # untracked case above. `git` raises on a nonzero rc.
    git(project.project, "ls-files", "--error-unmatch", ".gitignore")
    engine, _ = make_engine(
        project,
        [
            _operator_edit_dev_effect(
                project, "1-1-a", rel_path=".gitignore", marker="# operator edit\n", stage=False
            ),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds and "story-escalated" not in kinds
    # tolerated, NOT cleaned: the guard never touches a stray it decided to let through
    assert (project.project / ".gitignore").read_text().endswith("# operator edit\n")
    assert "merge-target-cleaned" not in kinds
    # ...and no commit on the target branch took a copy of it on the way past. The
    # non-empty check is not decoration: `any()` over an empty history is False, so
    # a read that silently found no commits would pass this line for the wrong reason.
    versions = _committed_versions(project, ".gitignore")
    assert versions and not any("# operator edit" in v for v in versions)
    # walking past operator dirt is journaled, exactly as cleaning a leak is
    tolerated = next(e for e in engine.journal.entries() if e["kind"] == "merge-target-tolerated")
    assert tolerated["paths"] == [".gitignore"]
    assert tolerated["story_key"] == "1-1-a"
    assert tolerated["branch"] == "bmad-loop/test-run/1-1-a"
    assert "merge-preflight-refused" not in kinds


def test_merge_refuses_dirt_on_a_path_the_run_commits_for_itself(project):
    """The data-safety half of #618. An unstaged edit is inert for the MERGE and is
    tolerated by the row above — but not when it sits on a path the RUN itself
    commits after the merge, and the sprint board is one of those.

    `_carry_board_advance` calls `verify.commit_paths`, which runs
    `git add -- :(literal)<board>` and then a pathspec commit, so it takes whatever
    the working tree holds at that path no matter who wrote it. Left tolerated, the
    operator's private edit rides out under `chore(sprint-status): carry 1-1-a to
    done` — their bytes, the run's name, and a CLEAN tree afterwards, which is
    exactly why nothing surfaces it.

    Reaching that requires the board to be dirty in the main checkout AND outside the
    branch's incoming set, and this row's setup is the shape that produces it rather
    than decoration:

    * the board is committed with the row ALREADY at the target, so the unit
      worktree checks that out, `_post_dev_state_sync`'s advance writes nothing there
      and the board never enters `finalize_commit`'s `git add -A`. It is a stray, not
      an incoming collision — the ordinary tracked board rides the merge instead, and
      a stray inside the incoming set would be restored rather than swept.
    * the operator reopens the row in their own checkout WITHOUT committing, which is
      what `_pick_next` (main board, on disk) reads to pick the story at all, and
      appends a private note beside it.

    The last assertion reads git history, not the working tree, and that is the whole
    point: the measured failure leaves the tree clean and the file's bytes unchanged
    on disk, so "the edit is still there" is true in BOTH the safe and the unsafe
    outcome. Only the committed blobs tell them apart.
    """
    marker = "# operator: reopened locally, do not ship\n"
    commit_sprint(project, {"1-1-a": "done"})
    board = project.sprint_status
    rel = board.relative_to(project.project).as_posix()
    set_sprint(project, "1-1-a", "ready-for-dev")
    board.write_text(board.read_text(encoding="utf-8") + marker, encoding="utf-8")
    before = board.read_text(encoding="utf-8")
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and summary.done == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    # the carry clause, not the staged-changes one: unstaging is no remedy for a path
    # this run is going to commit either way.
    assert "bookkeeping commit" in reason and "staged changes" not in reason
    assert rel in reason
    # the operator's bytes are byte-intact — the guard refuses, it never repairs
    assert board.read_text(encoding="utf-8") == before
    # ...and no commit on the target branch carries them. `_committed_versions` is
    # non-empty here (commit_sprint committed the board), so this is not the vacuous
    # pass an empty history would give.
    versions = _committed_versions(project, rel)
    assert versions and not any(marker.strip() in v for v in versions)
    assert not any(
        "chore(sprint-status)" in s for s in git(project.project, "log", "--format=%s").splitlines()
    )
    # branch kept for manual merge; nothing was cleaned or walked past
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    kinds = journal_kinds(engine)
    assert "merge-target-cleaned" not in kinds and "merge-target-tolerated" not in kinds


def _ledger_edit_dev_effect(project, story_key, *, marker):
    """`wt_dev_effect` (no follow-up review) that then appends `marker` UNSTAGED to
    the tracked deferred-work ledger in the MAIN checkout — an operator's own edit
    the branch never touches, so it is a stray outside the incoming set."""
    base = wt_dev_effect(project, story_key, followup_review=False)

    def effect(spec):
        result = base(spec)
        ledger = project.deferred_work
        ledger.write_text(ledger.read_text(encoding="utf-8") + marker, encoding="utf-8")
        return result

    return effect


def _commit_ledger_and_sprint(project, statuses):
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("# Deferred Work\n", encoding="utf-8")
    commit_sprint(project, statuses)
    rel = project.deferred_work.relative_to(project.project).as_posix()
    git(project.project, "ls-files", "--error-unmatch", "--", rel)  # really tracked
    return rel


def test_merge_tolerates_unrelated_ledger_edit_when_the_task_carries_nothing(project):
    """DW-354. The ledger is protected because the run's post-merge carries commit
    it by pathspec — but only a task that OWES the ledger a payload (harvested
    deferrals, story or bundle closes) ever runs that commit. A task with none never
    touches the ledger after the merge, so an operator's unstaged edit there is as
    inert as any other unstaged stray and must not pause the run.

    Ablation: protect the tracked ledger unconditionally in
    `_carried_artifact_rels` and this row escalates with the bookkeeping clause."""
    marker = "<!-- operator: local note -->\n"
    rel = _commit_ledger_and_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [_ledger_edit_dev_effect(project, "1-1-a", marker=marker)])

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds and "story-escalated" not in kinds
    tolerated = next(e for e in engine.journal.entries() if e["kind"] == "merge-target-tolerated")
    assert tolerated["paths"] == [rel]
    # the edit is neither reverted nor committed
    assert project.deferred_work.read_text(encoding="utf-8").endswith(marker)
    versions = _committed_versions(project, rel)
    assert versions and not any(marker.strip() in v for v in versions)


def test_merge_refuses_ledger_edit_when_the_task_carries_into_the_ledger(project):
    """DW-354's other half: a task owing the ledger a harvest payload WILL commit the
    ledger by pathspec after the merge, so the operator's unstaged edit there would
    ride out under the run's `chore(deferred-work)` message — the #618 refusal stands.

    The obligation is set on the task directly rather than produced by a
    `deferred:` harvest: with a TRACKED ledger the in-worktree harvest writes the
    unit's own ledger copy, which rides the branch commit, so the ledger lands in
    the incoming set and never reaches this guard. A record carried over the unit
    (a retained/replayed harvest) is the shape that leaves the ledger a stray with
    the carry still owed."""
    marker = "<!-- operator: local note -->\n"
    rel = _commit_ledger_and_sprint(project, {"1-1-a": "ready-for-dev"})
    holder: dict[str, Engine] = {}
    base = _ledger_edit_dev_effect(project, "1-1-a", marker=marker)

    def effect(spec):
        holder["engine"].state.tasks["1-1-a"].harvested_deferrals = [_harvest_record()]
        return base(spec)

    engine, _ = make_engine(project, [effect])
    holder["engine"] = engine

    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and summary.done == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert "bookkeeping commit" in reason and rel in reason
    assert project.deferred_work.read_text(encoding="utf-8").endswith(marker)
    versions = _committed_versions(project, rel)
    assert versions and not any(marker.strip() in v for v in versions)
    assert "merge-target-tolerated" not in journal_kinds(engine)


@pytest.mark.parametrize(
    ("obligation", "ledger", "board"),
    [
        ({"harvested_deferrals": [_harvest_record()]}, True, False),
        ({"story_closes_intended": ["DW-1"]}, True, False),
        ({"bundle_closes_intended": ["DW-1"]}, True, False),
        # the latch can outlive its payload: never an obligation by itself
        ({"harvest_carry_commit_pending": True}, False, False),
        ({"board_advance_intended": "done"}, False, True),
        ({"board_advance_intended": "done", "story_closes_intended": ["DW-1"]}, True, True),
        ({}, False, False),
    ],
    ids=[
        "harvest",
        "story-closes",
        "bundle-closes",
        "harvest-commit-pending-alone",
        "board-advance",
        "board-and-ledger",
        "none",
    ],
)
def test_carried_artifact_rels_protects_only_what_the_task_carries(
    project, obligation, ledger, board
):
    """DW-354 at the lowest layer: a TRACKED carried artifact is protected only when
    the task carries a write to it — the ledger under a ledger payload, the board
    under a recorded `board_advance_intended`."""
    ledger_rel = _commit_ledger_and_sprint(project, {"1-1-a": "ready-for-dev"})
    board_rel = project.sprint_status.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [])
    task = StoryTask("1-1-a", 1, **obligation)

    rels = engine._worktree_flow._carried_artifact_rels(project.project, task)

    expected = ((board_rel,) if board else ()) + ((ledger_rel,) if ledger else ())
    assert rels == expected


def _main_src_edit_dev_effect(project, story_key, *, marker):
    """`wt_dev_effect` (no follow-up review) that then appends `marker` UNSTAGED to
    `src.txt` in the MAIN checkout — a file the branch also changes, so the edit
    lies INSIDE the incoming set and the pre-flight cleans it."""
    base = wt_dev_effect(project, story_key, followup_review=False)

    def effect(spec):
        result = base(spec)
        src = project.project / "src.txt"
        src.write_text(src.read_text(encoding="utf-8") + marker, encoding="utf-8")
        return result

    return effect


def test_merge_preflight_parks_an_operator_edit_to_an_incoming_tracked_path(project):
    """DW-356. `src.txt` is tracked on the target AND changed by the branch, so an
    operator's uncommitted edit to it in the main checkout lies inside the incoming
    set and the pre-flight restores it with `checkout --`. Those bytes used to be
    gone — never committed, no ref. Now they are parked first under a
    `refs/merge-preflight-preserve/*` ref, journaled as `merge-target-preserved`,
    and the merge still flows.

    Ablation: drop the snapshot call in `apply_incoming_collision_plan` and the
    event and the ref are both absent."""
    marker = "operator's uncommitted src edit\n"
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [_main_src_edit_dev_effect(project, "1-1-a", marker=marker)])

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and summary.escalated == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    entries = engine.journal.entries()
    kinds = [e["kind"] for e in entries]
    assert kinds.index("merge-target-preserved") < kinds.index("merge-target-cleaned")
    preserved = next(e for e in entries if e["kind"] == "merge-target-preserved")
    assert preserved["paths"] == ["src.txt"]
    assert preserved["story_key"] == "1-1-a"
    assert preserved["branch"] == "bmad-loop/test-run/1-1-a"
    ref = preserved["ref"]
    assert ref.startswith("refs/merge-preflight-preserve/")
    assert marker.strip() in git(project.project, "show", f"{ref}:src.txt")
    # the merged branch content, not the operator's edit, is on the target
    src = (project.project / "src.txt").read_text(encoding="utf-8")
    assert marker.strip() not in src and "change for 1-1-a" in src


def test_merge_preflight_snapshot_fault_escalates_naming_the_preservation(project, monkeypatch):
    """DW-356's failure arm on the no-receipt leg: when the operator's bytes cannot
    be parked, nothing is cleaned and the unit escalates with a reason that names the
    failed preservation and the path — never the stray-dirt guard's "Commit, stash or
    revert" wording (these paths lie INSIDE the incoming set) nor the env-fault text.

    Ablation: drop the `MergePreflightPreserveError` arm in `merge_local` and the
    generic GitError arm words it as the guard refusal."""
    marker = "operator's uncommitted src edit\n"
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    def refuse(_repo, _paths):
        raise verify.GitError("simulated snapshot fault")

    monkeypatch.setattr(verify, "_preserve_collision_paths", refuse)
    engine, _ = make_engine(project, [_main_src_edit_dev_effect(project, "1-1-a", marker=marker)])

    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and summary.done == 0
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert "could not park" in reason and "src.txt" in reason
    assert "simulated snapshot fault" in reason
    # only the leg-specific reason says these two; the generic arms never do
    assert "nothing was cleaned" in reason
    assert "save or discard your uncommitted edits to those paths" in reason
    assert reason.count("could not park") == 1  # the exception says it, once
    # git's detail precedes the remedy; the resume hint is escalate_unit's alone
    assert reason.index("simulated snapshot fault") < reason.index("save or discard")
    assert "bmad-loop resume" not in reason
    assert "Commit, stash or revert" not in reason
    assert "could not reconcile the target checkout" not in reason
    # nothing was cleaned: the operator's bytes are still on disk
    assert (project.project / "src.txt").read_text(encoding="utf-8").endswith(marker)
    kinds = journal_kinds(engine)
    assert "merge-target-cleaned" not in kinds and "merge-target-preserved" not in kinds
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


@pytest.mark.parametrize(
    "make_exc",
    [
        lambda: OSError(13, "Permission denied"),
        lambda: RuntimeError("Permission denied while resolving collision cleanup"),
        lambda: verify.GitSpawnError("git status failed to spawn: Permission denied"),
    ],
    ids=["fs-oserror", "fs-runtimeerror", "git-spawn"],
)
def test_merge_env_fault_during_target_clean_keeps_branch_and_escalates(
    project, monkeypatch, make_exc
):
    """#343: `clean_incoming_collisions` mutates the checkout directly
    (resolve/unlink/rmdir), so non-spawn FS faults arrive as plain OSError or
    RuntimeError values no chokepoint can translate — and its git reads can raise
    a typed GitSpawnError. The guard must treat all three like any other reconcile
    failure: keep the branch and escalate rather than crash a DONE unit
    mid-merge — and the escalation must name the environment fault, not
    claim stray uncommitted files that may not exist.

    Ablation targets: remove `RuntimeError` only from `merge_local`'s catch and the
    fs-runtimeerror row fails because the run crashes. Keep that catch but remove
    `RuntimeError` only from its environmental `isinstance` arm and the same row
    fails on stray-dirt guidance; the underlying-fault guidance is required."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = make_exc()

    def env_fault(*a, **kw):
        raise exc

    monkeypatch.setattr(verify, "clean_incoming_collisions", env_fault)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert "Permission denied" in reason
    # environment fault, not the stray-dirt refusal. The second assertion is the
    # discriminator and must name a phrase only the stray-dirt arm carries — there
    # may be no stray files at all here, so that arm's remediation must not leak in.
    assert "could not reconcile" in reason
    assert "Commit, stash or revert" not in reason
    assert_escalated_merge_remedy(reason)
    # branch kept for manual merge — the unit's work is not stranded
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def assert_escalated_merge_remedy(reason: str, run_id: str = "test-run") -> None:
    """DW-683: an escalated merge-back reason names the two `resolve` forms that
    finish the unit, never a plain `bmad-loop resume`, which skips an escalated
    story and pauses again."""
    assert f"`bmad-loop resolve {run_id} --adopt-branch`" in reason
    assert f"`bmad-loop resolve {run_id}` to re-arm and re-drive it" in reason
    assert "bmad-loop resume" not in reason


# One phrase per escalation shape. The test asserts its own row's phrase present and
# every OTHER row's absent, so the set is written once here rather than as a per-row
# exclusion list that silently stops covering a shape the moment one is added.
def _raise_on_main_checkout(engine, exc):
    """A `verify.merge_branch` fake that raises ``exc`` only for the MAIN checkout
    (the target's advance) and runs the real merge elsewhere — the integration
    candidate composes for real, so the main-checkout failure arms stay pinned."""
    real = verify.merge_branch

    def fake(repo, *a, **kw):
        if Path(repo).resolve() == engine.paths.repo_root.resolve():
            raise exc
        return real(repo, *a, **kw)

    return fake


@pytest.mark.parametrize(
    "paths, restored, present, absent",
    [
        (("Assets/Gen.cs",), True, "Clear those first", "needs nothing from you"),
        ((), True, "needs nothing from you", "Clear those first"),
        ((), False, "could NOT be rolled back", "needs nothing from you"),
    ],
    ids=["untracked-residue", "tracked-restored", "tracked-restore-failed"],
)
def test_half_applied_escalation_asks_only_for_the_residue_that_survives(
    project, monkeypatch, paths, restored, present, absent
):
    """A half-applied checkout leaves residue on two axes, and only one of them is
    ever the operator's job — so this escalation composes its middle instead of
    stating both every time.

    An incoming path the target did not track lands untracked and no restore
    reaches it, so they clear it. One it DID track was rewritten in place and
    `merge_branch` has already reset it, so asking them to clear anything would
    send them to a checkout that is already correct. The third row is that same
    tracked case with the reset ALSO failed, which inverts the instruction: the
    tree is still holding incoming content and has to be restored before the cause
    is worth fixing, exactly as `MergeCommitRefusedError.restored` does for its own
    neighbour.

    Each row asserts its phrase present AND another row's absent, because presence
    alone passes for a message that simply says everything unconditionally — which
    is the failure mode a composed message has and a fixed one does not.

    Ablation: drop the `e.restored` branch and keep only the `e.paths` clause, and
    the two tracked rows fail on the presence half; make every clause
    unconditional instead and all three fail on the absence half."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = verify.MergeHalfAppliedError(
        "git merge --ff-only feat failed in /repo (failed part-way through checkout): "
        "fatal: smudge filter boom failed",
        paths=paths,
        restored=restored,
    )

    monkeypatch.setattr(verify, "merge_branch", _raise_on_main_checkout(engine, exc))
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    reason = engine.state.paused_reason or ""
    assert present in reason
    assert absent not in reason


def test_half_applied_escalation_with_both_residues_orders_restore_first(project, monkeypatch):
    """When BOTH residue axes survive — untracked paths to clear AND a tracked
    rewrite whose rollback failed — the two asks must agree on an order. The
    restore leads: a resume dies on the tracked residue first, and its clause
    says "before anything else" and has to mean it. The untracked clause then
    defers ("Then clear those") instead of also claiming first place — the
    composed message used to say "Clear those first" and "before anything else"
    about two different steps in the same breath.

    Both `.index` calls double as presence asserts (ValueError = red), so the
    row pins composition AND order in one place.

    Ablation: swap the two `steps.append` blocks back and this row fails on the
    order; make the untracked clause unconditional "Clear those first" and it
    fails on the phrase. The three matrix rows above stay green — none of them
    stages both residues at once, which is why this row exists."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = verify.MergeHalfAppliedError(
        "git merge --ff-only feat failed in /repo (failed part-way through checkout): "
        "fatal: smudge filter boom failed; AND git reset --hard HEAD failed "
        "(tree not restored): fatal: could not reset",
        paths=("Assets/Gen.cs",),
        restored=False,
    )

    monkeypatch.setattr(verify, "merge_branch", _raise_on_main_checkout(engine, exc))
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    reason = engine.state.paused_reason or ""
    assert "Clear those first" not in reason  # the restore is first; this may not claim it
    restore_at = reason.index("could NOT be rolled back")
    clear_at = reason.index("Then clear those")
    assert restore_at < clear_at
    assert "Assets/Gen.cs" in reason


def test_half_applied_escalation_prescribes_a_path_scoped_restore(project, monkeypatch):
    """The failed-restore clause hands the operator the SAME path-scoped write the
    run itself attempted — `git checkout HEAD --` over `e.rewritten` — never the
    repo-wide `git reset --hard HEAD` it used to prescribe. That advice went stale
    the moment the restore became per-path: the restore can now fail with the
    operator's own uncommitted work elsewhere in the tree (per-path attribution is
    what allows it to run over such a tree at all), so following the old
    prescription would flatten exactly the work the attribution spared.

    Ablation: put the `git reset --hard HEAD` wording back in the clause and this
    row fails on both command assertions; drop the `e.rewritten` interpolation
    and it fails on the path."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = verify.MergeHalfAppliedError(
        "git merge --ff-only feat failed in /repo (failed part-way through checkout): "
        "fatal: smudge filter boom; AND git checkout HEAD -- <paths> failed "
        "(tracked residue not restored): fatal: could not restore",
        restored=False,
        rewritten=("boards/sprint.yaml",),
    )

    monkeypatch.setattr(verify, "merge_branch", _raise_on_main_checkout(engine, exc))
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    reason = engine.state.paused_reason or ""
    assert "`git checkout HEAD -- boards/sprint.yaml`" in reason
    assert "reset --hard HEAD` in" not in reason  # the repo-wide advice is gone
    assert "never a repo-wide `git reset --hard`" in reason


def test_half_applied_merge_escalation_names_the_residue_from_the_exception_paths(
    project, monkeypatch
):
    """The half-applied arm names the leftover files from the exception's `paths`
    attribute, not by echoing git's text.

    Both channels normally carry the same names, which is exactly why the matrix
    row above cannot test this: its pass-through assertion (`git's own text is in
    the reason`) stays true even if the arm ignores `paths` entirely. So this row
    stages an exception whose MESSAGE never mentions the file and whose `paths`
    does — the only shape where the two channels disagree — and asserts the name
    reaches the operator anyway.

    It is worth an arm of its own because the name is the actionable half. The
    residue blocks every subsequent attempt as a pre-flight refusal, so an
    escalation that says "some files were left behind" without saying WHICH sends
    the operator to diff a checkout the run has been told to tolerate strays in.

    Ablation: replace `residue` with a fixed phrase, or build it from `str(e)`
    instead of `e.paths`, and this row fails alone — every matrix row above stays
    green, since there the two channels agree."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = verify.MergeHalfAppliedError(
        "git merge --squash feat failed in /repo (failed part-way through checkout): "
        "fatal: smudge filter boom failed",  # deliberately names no path
        paths=("Assets/Generated.cs", "notes.txt"),
    )

    monkeypatch.setattr(verify, "merge_branch", _raise_on_main_checkout(engine, exc))
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    reason = engine.state.paused_reason or ""
    assert "Assets/Generated.cs" in reason and "notes.txt" in reason


_MERGE_FAILURE_PHRASES = (
    "refused by git before it started",
    "the target checkout is back as it was",
    "left MID-MERGE",
    "left STAGED",
    "content conflict",
    "failed PART-WAY THROUGH",
    "UNVERIFIED",
    "was not classified",
    "a merge this run did not start",
)


@pytest.mark.parametrize(
    "make_exc, present",
    [
        (
            lambda: verify.MergePreflightError(
                "git merge --squash feat failed in /repo (refused before starting): "
                "error: The following untracked working tree files would be "
                "overwritten by merge:\n\tleak.cs"
            ),
            "refused by git before it started",
        ),
        (
            lambda: verify.MergeCommitRefusedError(
                "git merge --no-ff feat failed in /repo (merged, but git refused the "
                "commit): error: gpg failed to sign the data"
            ),
            "the target checkout is back as it was",
        ),
        (
            lambda: verify.MergeCommitRefusedError(
                "git merge --no-ff feat failed in /repo (merged, but git refused the "
                "commit): error: gpg failed to sign the data; AND git merge --abort "
                "failed (repo left mid-merge): fatal: could not abort",
                restored=False,
            ),
            "left MID-MERGE",
        ),
        (
            lambda: verify.MergeCommitRefusedError(
                "git commit (squash feat) failed in /repo (merged, but git refused "
                "the commit): error: gpg failed to sign the data; the squash result "
                "is left staged (not rolled back: the checkout already carried "
                "uncommitted work, which `reset --hard` would destroy with it)",
                restored=False,
                staged=True,
            ),
            "left STAGED",
        ),
        (
            lambda: verify.MergeConflictError(
                "git merge --no-ff feat failed in /repo (conflict): "
                "CONFLICT (content): Merge conflict in src.txt"
            ),
            "content conflict",
        ),
        (
            lambda: verify.MergeHalfAppliedError(
                "git merge --squash feat failed in /repo (failed part-way through "
                "checkout): fatal: zzz.dat: smudge filter boom failed; left untracked "
                "in /repo: aaa.txt",
                paths=("aaa.txt",),
            ),
            "failed PART-WAY THROUGH",
        ),
        (
            lambda: verify.MergeResidueUnreadError(
                "git merge --squash feat failed in /repo (checkout state unverified): "
                "fatal: zzz.dat: smudge filter boom failed; AND the residue probe "
                "failed: git ls-files --others failed in /repo: probe boom"
            ),
            "UNVERIFIED",
        ),
        (
            lambda: verify.GitError(
                "git merge --no-ff feat failed in /repo: fatal: some state no probe measured"
            ),
            "was not classified",
        ),
        (
            lambda: verify.MergeForeignStateError(
                "a merge is already in progress in /repo (MERGE_HEAD exists) that this "
                "merge did not start; it was left untouched"
            ),
            "a merge this run did not start",
        ),
    ],
    ids=[
        "preflight-refusal",
        "commit-refused",
        "commit-refused-unrestored",
        "commit-refused-staged",
        "content-conflict",
        "half-applied",
        "residue-unread",
        "unclassified",
        "foreign-merge",
    ],
)
def test_merge_failure_escalation_tells_a_preflight_refusal_from_a_conflict(
    project, monkeypatch, make_exc, present
):
    """#619: `merge_local` caught every `verify.GitError` out of `merge_branch` and
    told the operator to resolve "a content conflict against the target". Most of
    those failures are git declining at pre-flight — nothing merged, the checkout
    untouched, no markers anywhere — so the guidance sent them looking for a
    conflict that does not exist. `MergePreflightError` is a GitError subclass, so
    the two arms must be ordered subclass-first for the split to exist at all.

    Each row asserts its own phrase PRESENT and every OTHER row's phrase ABSENT. The
    absence half is the discriminator: a single catch-all arm still makes each row's
    own phrase appear on one of them, and only the cross-check catches the collapse.
    Every other rather than one neighbour, because past two arms a pair can collapse
    into each other while the rest stay distinct.

    `commit-refused` is the third state (#619): git merged cleanly and then declined
    to COMMIT — a `pre-merge-commit`/`commit-msg` hook, or a signing step. Its arm
    exists because neither neighbour's remedy fits it.

    `commit-refused-unrestored` is that state with the abort ALSO failed. It is a
    row and not a footnote because the two differ in what the operator must do
    FIRST: a resume over a mid-merge checkout dies on the merge state however well
    they fix the hook, so a message claiming the checkout was restored costs them
    the one step that unblocks it.

    `commit-refused-staged` is the squash leg's strand of that same state: its
    commit is the leg's own `git commit` after the merge already staged the
    result, so there is no MERGE_HEAD and "recover the merge" would be fiction —
    the squash result is sitting STAGED and clearing it is the first step. The
    `staged` flag is what parts the two unrestored wordings, which is the row's
    whole point.

    `content-conflict` pins the TYPED conflict arm: the conflict is measured
    (unmerged stages) and raised as `MergeConflictError`, so the resolve-by-hand
    wording rides the measurement rather than the absence of a better match.

    `unclassified` pins the demoted catch-all. A bare `GitError` is a state
    nothing measured, and the arm now says so — run `git status`, git's text
    names the cause — instead of prescribing conflict resolution for it. Six
    mislabeled git states in a row reached operators through the old wording;
    this row is what turns a hypothetical seventh into a vague-but-true message
    instead of a precise fiction.

    `half-applied` is the fourth state: git died part-way through the checkout and
    left incoming files behind, untracked. It reaches `merge_local` as a SIBLING of
    the pre-flight error rather than a subclass, so it needs an arm of its own —
    and it is the row the cross-check matters most for, since the phrase it must
    never carry is the pre-flight arm's "the target checkout is unchanged" claim,
    which is false here in the exact clause the operator acts on.

    `residue-unread` is the terminal state: the merge failed and the post-merge
    residue reading failed too, so neither the pre-flight claim (the checkout is
    unchanged) nor the half-applied one (these files were left) is available. Its
    arm says the state is UNVERIFIED and sends the operator to their own
    `git status` — the reading the run could not take. Without the arm it falls
    to the content-conflict catch-all, which is the #619 defect wearing a probe
    error's text.

    Ablation: delete either subclass arm from `merge_local` and its rows fail on
    both halves while the others stay green; collapse the `e.restored` branch to the
    restored wording and only `commit-refused-unrestored` reddens. Every verify-layer
    row stays green throughout, because this is the wiring axis and those are the
    predicate axis."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = make_exc()

    def refuse_merge(*a, **kw):
        raise exc

    monkeypatch.setattr(verify, "merge_branch", refuse_merge)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert present in reason
    for phrase in _MERGE_FAILURE_PHRASES:
        if phrase != present:
            assert phrase not in reason
    assert str(exc).splitlines()[0] in reason  # git's own text is passed through
    assert_escalated_merge_remedy(reason)
    # branch kept for manual merge — the unit's work is not stranded either way
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


# The same rows as the test above, applied to its main-checkout twin below.
_ROWS_MARK = test_merge_failure_escalation_tells_a_preflight_refusal_from_a_conflict.pytestmark[0]
_MERGE_FAILURE_ROWS = pytest.mark.parametrize(*_ROWS_MARK.args, **_ROWS_MARK.kwargs)


@_MERGE_FAILURE_ROWS
def test_main_checkout_merge_failure_escalation_keeps_its_phrase_contract(
    project, monkeypatch, make_exc, present
):
    """The test above now reaches `_escalate_candidate_failure` (its fake raises on
    the candidate compose too); this twin raises only on the MAIN checkout, so the
    candidate composes for real and the target's `--ff-only` advance hits
    `merge_local`'s own arms. Same contract: each row's phrase present, every other
    row's absent, git's text passed through, branch kept."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    exc = make_exc()
    monkeypatch.setattr(verify, "merge_branch", _raise_on_main_checkout(engine, exc))
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    reason = engine.state.paused_reason or ""
    assert present in reason
    for phrase in _MERGE_FAILURE_PHRASES:
        if phrase != present:
            assert phrase not in reason
    assert "while composing the integration candidate" not in reason
    assert str(exc).splitlines()[0] in reason
    assert_escalated_merge_remedy(reason)
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")


def test_spec_paths_serialize_relative_to_worktree_or_preserve_absolute_paths():
    """Both spec paths stay portable without rewriting paths the worktree does not own.

    The exact relative pins also hold the separator: relative paths persist with
    forward slashes (as_posix), so a state.json written under one OS reads back
    identically under another."""
    task = StoryTask(story_key="1-1-a", epic=1, phase=Phase.DEFERRED)
    task.worktree_path = "/repo/.bmad-loop/runs/run/worktrees/1-1-a"
    task.spec_file = "/repo/.bmad-loop/runs/run/worktrees/1-1-a/_out/spec.md"
    task.dispatched_spec_file = "/repo/.bmad-loop/runs/run/worktrees/1-1-a/_out/dispatched.md"
    assert task.to_dict()["spec_file"] == "_out/spec.md"
    assert task.to_dict()["dispatched_spec_file"] == "_out/dispatched.md"
    # specs living outside the worktree stay absolute
    task.spec_file = "/elsewhere/spec.md"
    task.dispatched_spec_file = "/elsewhere/dispatched.md"
    assert task.to_dict()["spec_file"] == "/elsewhere/spec.md"
    assert task.to_dict()["dispatched_spec_file"] == "/elsewhere/dispatched.md"
    # in-place mode (no worktree) is unchanged
    task.worktree_path = ""
    task.spec_file = "/repo/_out/spec.md"
    task.dispatched_spec_file = "/repo/_out/dispatched.md"
    assert task.to_dict()["spec_file"] == "/repo/_out/spec.md"
    assert task.to_dict()["dispatched_spec_file"] == "/repo/_out/dispatched.md"


# ---------------------------------------------- gh-139 resilient teardown


def _open_unit(project, key="1-1-a", branch_per="story"):
    """Mount a real unit worktree (commits the sprint board first, like every
    direct-open test) and return (unit, run_dir)."""
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {key: "ready-for-dev"})
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    unit = open_unit_workspace(
        project.project, project, "test-run", key, "main", branch_per, run_dir
    )
    return unit, run_dir


def _drop_admin_entry(project):
    """Delete git's worktree admin dir under the main repo, reproducing the
    gh-139 post-ENOTEMPTY state where both `git worktree remove` calls fail with
    'is not a working tree'. Exactly one linked worktree is open at call time."""
    admin = list((project.project / ".git" / "worktrees").iterdir())
    assert len(admin) == 1
    shutil.rmtree(admin[0])


def test_close_after_admin_entry_dropped_degrades_not_crashes(project):
    """gh-139 fingerprint: a process the just-ended session left running keeps
    `git worktree remove` from clearing the tree (ENOTEMPTY), and by then git has
    already dropped its admin entry — so the force=True retry fails with 'is not a
    working tree' and the second GitError used to crash the whole run after the
    merge already landed. Teardown now degrades: rmtree+prune reclaim the dir, the
    branch is still deleted, and the failure is reported, not raised."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)
    _drop_admin_entry(project)

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )

    assert not unit.path.exists()  # rmtree reclaimed the stuck dir
    assert not branch_exists(project.project, unit.branch)  # prune freed it → deleted
    assert len(reports) == 1 and "is not a working tree" in reports[0]


def test_close_degrades_when_branch_delete_fails(project, monkeypatch):
    """The branch-delete tail is the second crash door: a `delete_branch` GitError
    is degraded to a report, not raised, so a merged unit's run still completes."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)

    def boom(*a, **k):
        raise verify.GitError("branch is checked out elsewhere")

    monkeypatch.setattr(verify, "delete_branch", boom)

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )
    assert not unit.path.exists()  # the worktree itself removed cleanly
    assert len(reports) == 1 and "branch delete failed" in reports[0]


def test_close_dirty_tree_force_retry_is_not_degraded(project):
    """A stray untracked file makes the plain `git worktree remove` refuse; the
    force=True retry clears it. That is the ordinary dirty-tree case, not a
    degradation — no report is emitted and behavior matches today."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)
    (unit.path / "stray.txt").write_text("dirty\n")  # untracked → plain remove refuses

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )
    assert not unit.path.exists()  # force retry handled the dirty tree
    assert not branch_exists(project.project, unit.branch)
    assert reports == []  # NOT a degradation


def test_close_deferred_without_keep_degrades(project, monkeypatch):
    """The DEFERRED, no-keep teardown (success=False) runs the same fallback chain:
    the patch is already captured, so a dropped admin entry degrades to a report
    while the worktree is reclaimed via rmtree+prune — the run continues. (In the
    real gh-139 sequence capture runs before the remove drops the admin entry;
    dropping it up front here would break capture too and flip the close into the
    capture-failure preserve path, so pin capture to its real-life outcome.)"""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)
    _drop_admin_entry(project)
    monkeypatch.setattr(verify, "capture_diff", lambda *a, **k: "")

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=False,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )
    assert not unit.path.exists()
    assert not branch_exists(project.project, unit.branch)
    assert len(reports) == 1 and "is not a working tree" in reports[0]


def test_close_capture_failure_preserves_worktree_and_branch(project, monkeypatch):
    """The teardown tail's premise is that a dropped unit's changes are already
    patch-captured — a failed capture (e.g. a #156 git timeout) breaks it, and
    tearing down anyway would destroy the only copy of the unit's work. The
    close must instead preserve the worktree + branch (as if keep_failed) and
    report the degradation."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)

    def boom(*a, **k):
        raise verify.GitError("git diff timed out")

    monkeypatch.setattr(verify, "capture_diff", boom)

    reports: list[str] = []
    patch = close_unit_workspace(
        unit,
        success=False,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )

    assert patch is None
    assert unit.path.exists()  # preserved: the worktree holds the only copy
    assert branch_exists(project.project, unit.branch)
    assert len(reports) == 1 and "diff capture failed" in reports[0]


@pytest.mark.parametrize("capture", ["empty", "failed"])
def test_close_forensic_extra_writes_the_patch_without_a_git_diff(project, monkeypatch, capture):
    """DW-479: a pinned-config edit can be a unit's only change — `git diff` is then
    empty — and a failed capture must not swallow it either: a non-empty
    `forensic_extra` writes the patch on its own. Ablation: append the extra after
    the `if diff:` write and both rows return None."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)

    def capture_diff(*a, **k):
        if capture == "failed":
            raise verify.GitError("git diff timed out")
        return ""

    monkeypatch.setattr(verify, "capture_diff", capture_diff)
    extra = "# bmad-loop (DW-479): pinned\n"

    patch = close_unit_workspace(
        unit,
        success=False,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=lambda _msg: None,
        forensic_extra=extra,
    )

    assert patch is not None and patch.read_text(encoding="utf-8") == extra


def test_close_capture_failure_frees_shared_branch(project, monkeypatch):
    """branch_per=run: a worktree preserved by a failed capture holds the shared
    run branch, which would collide with every later unit's mount (gh-138). The
    detach_kept handling must apply to this preserve path exactly as it does to
    keep_failed: HEAD detaches, so the branch is mountable elsewhere."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project, branch_per="run")

    def boom(*a, **k):
        raise verify.GitError("git diff timed out")

    monkeypatch.setattr(verify, "capture_diff", boom)

    close_unit_workspace(
        unit,
        success=False,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        detach_kept=True,
        on_teardown_degraded=lambda _msg: None,
    )

    assert unit.path.exists()  # preserved for recovery
    # the shared branch is free again: a sibling worktree can mount it
    sibling = run_dir / "worktrees" / "1-1-b"
    verify.worktree_add(project.project, sibling, unit.branch, create=False)


def test_close_notes_leftover_path_when_rmtree_loses_race(project, monkeypatch):
    """If the writing process recreates files faster than rmtree(ignore_errors)
    can clear them, the dir survives the fallback. The degraded report then names
    the leftover path — the dir lives under the gitignored run dir and is reclaimed
    later by trim_run_dir / clean, so the run still continues."""
    from bmad_loop import workspace
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)
    _drop_admin_entry(project)  # force both worktree_remove calls to fail
    # rmtree loses the race: the dir survives the fallback (deterministic no-op)
    monkeypatch.setattr(workspace.shutil, "rmtree", lambda *a, **k: None)

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )
    assert unit.path.exists()  # the no-op rmtree left it in place
    assert len(reports) == 1
    assert str(unit.path) in reports[0] and "still present" in reports[0]


def test_close_double_degradation_reports_both(project, monkeypatch):
    """Both teardown doors can fail in one close: a dropped admin entry degrades
    the worktree removal AND a raising delete_branch degrades the branch deletion.
    Both are reported, in order (worktree first, branch second), no raise."""
    from bmad_loop.workspace import close_unit_workspace

    unit, run_dir = _open_unit(project)
    _drop_admin_entry(project)

    def boom(*a, **k):
        raise verify.GitError("branch is checked out elsewhere")

    monkeypatch.setattr(verify, "delete_branch", boom)

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        on_teardown_degraded=reports.append,
    )
    assert len(reports) == 2
    assert "fell back to rmtree+prune" in reports[0]  # worktree-remove degradation first
    assert "branch delete failed" in reports[1]  # branch-delete degradation second


def test_discard_worktree_falls_back_to_rmtree_and_prunes(project):
    """Resume-restart discard: if `git worktree remove` can't clear a stale unit
    worktree (gh-139-style dropped admin entry), fall back to rmtree + prune so the
    same path is free to re-mount on resume, without raising."""
    from bmad_loop.workspace import discard_worktree

    unit, run_dir = _open_unit(project)
    _drop_admin_entry(project)

    discard_worktree(project.project, str(unit.path), unit.branch, run_dir=run_dir)  # no raise

    assert not unit.path.exists()  # rmtree reclaimed the stuck dir
    assert not branch_exists(project.project, unit.branch)  # pruned → deletable


def test_discard_refuses_rmtree_outside_run_worktrees_dir(project, tmp_path):
    """`task.worktree_path` arrives from persisted state (state.json), which can
    be corrupt or hand-edited. git itself refuses to remove a dir that is not a
    worktree — but that very refusal used to hand the path to the rmtree
    fallback, which validates nothing. The fallback must decline any path that
    does not resolve under this run's worktrees dir."""
    from bmad_loop.workspace import discard_worktree

    victim = tmp_path / "not-a-worktree"
    victim.mkdir()
    (victim / "precious.txt").write_text("do not delete\n")
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"

    discard_worktree(project.project, str(victim), "", run_dir=run_dir)  # no raise

    assert (victim / "precious.txt").exists()  # confinement guard refused the rmtree


def test_close_refuses_rmtree_outside_run_worktrees_dir(project, tmp_path):
    """close_unit_workspace's rmtree fallback can receive a persisted path too
    (_reopen_unit rebuilds the UnitWorkspace from task.worktree_path on resume).
    A path outside the run's worktrees dir is never rmtree'd, and the degraded
    report says the fallback was refused."""
    from bmad_loop.workspace import UnitWorkspace, Workspace, close_unit_workspace

    victim = tmp_path / "elsewhere"
    victim.mkdir()
    (victim / "precious.txt").write_text("do not delete\n")
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    unit = UnitWorkspace(
        workspace=Workspace(root=victim, paths=project.rebased(victim)),
        repo_root=project.project,
        branch="bmad-loop/test-run/1-1-a",
        path=victim,
        baseline="",
    )

    reports: list[str] = []
    close_unit_workspace(
        unit,
        success=True,
        keep_failed=False,
        run_dir=run_dir,
        unit_key="1-1-a",
        delete_branch=False,
        on_teardown_degraded=reports.append,
    )

    assert (victim / "precious.txt").exists()  # confinement guard refused the rmtree
    assert len(reports) == 1 and "rmtree refused" in reports[0]


_LENDER_RUN_ID = "20261207-010203-beef"


def _open_lent_units(project, keys):
    """Mount real unit worktrees under a sibling WORKER run's ``worktrees/`` — the
    in-place mount a coordinator adopts — and return (units, parent run dir,
    lender worktrees dir). The parent is a different run of the same runs dir."""
    from bmad_loop.workspace import open_unit_workspace, unit_worktrees_dir

    commit_sprint(project, {key: "ready-for-dev" for key in keys})
    lender = runs.run_dir_for(project.project, _LENDER_RUN_ID)
    units = [
        open_unit_workspace(project.project, project, _LENDER_RUN_ID, key, "main", "story", lender)
        for key in keys
    ]
    return units, runs.run_dir_for(project.project, "test-run"), unit_worktrees_dir(lender)


def _always_fail_worktree_remove(monkeypatch):
    def always_fail(*a, **k):
        raise verify.GitError("worktree remove boom")

    monkeypatch.setattr(verify, "worktree_remove", always_fail)


def test_close_unit_workspace_rmtree_fallback_reaches_a_lent_mount(project, monkeypatch):
    """A coordinator tears down a unit it adopted IN PLACE: the mount lies under
    the lending worker run's ``worktrees/``, not its own. With both `git worktree
    remove` attempts failing, the rmtree fallback confined to ``root`` (the
    lender's worktrees dir, `WorktreeFlow.mount_confinement_root`) reclaims the
    mount; with ``root`` omitted the same fallback stays confined to the
    parent's own ``worktrees/`` and refuses.

    Ablation (performed): drop the ``root=root`` pass-through to
    `_rmtree_confined` in `close_unit_workspace` and the first close refuses the
    rmtree (the mount survives, the report names "rmtree refused"). Ablation
    (performed): drop the ``relative_to(root)`` confinement in `_rmtree_confined`
    and the root-less companion close deletes the mount it must refuse."""
    from bmad_loop.workspace import close_unit_workspace

    (lent, kept), parent_dir, lender_worktrees = _open_lent_units(project, ["1-1-a", "1-1-b"])
    assert lent.path.parent == lender_worktrees  # really mounted under the lender
    _always_fail_worktree_remove(monkeypatch)

    reports: list[str] = []
    close_unit_workspace(
        lent,
        success=True,
        keep_failed=False,
        run_dir=parent_dir,
        unit_key="1-1-a",
        root=lender_worktrees,
        on_teardown_degraded=reports.append,
    )
    assert not lent.path.exists()  # the confined rmtree reached the lent mount
    assert len(reports) == 1 and "fell back to rmtree+prune" in reports[0]
    assert "rmtree refused" not in reports[0]

    # companion: no root -> confined to the parent's own worktrees/, refused
    reports.clear()
    close_unit_workspace(
        kept,
        success=True,
        keep_failed=False,
        run_dir=parent_dir,
        unit_key="1-1-b",
        delete_branch=False,
        on_teardown_degraded=reports.append,
    )
    assert kept.path.is_dir()
    assert len(reports) == 1 and "rmtree refused" in reports[0]
    assert "this run's worktrees dir" in reports[0]


def test_discard_worktree_rmtree_fallback_reaches_a_lent_mount(project, monkeypatch):
    """The resume-restart discard twin of the close test above: ``root`` lets the
    rmtree fallback reclaim a mount adopted in place under a worker run's
    ``worktrees/``; without it the fallback stays confined to the parent's own
    ``worktrees/`` and spares the mount.

    Ablation (performed): drop the ``root=root`` pass-through to
    `_rmtree_confined` in `discard_worktree` and the lent mount survives; drop
    the ``relative_to(root)`` confinement in `_rmtree_confined` and the root-less
    discard deletes the mount it must spare."""
    from bmad_loop.workspace import discard_worktree

    (lent, kept), parent_dir, lender_worktrees = _open_lent_units(project, ["1-1-a", "1-1-b"])
    _always_fail_worktree_remove(monkeypatch)

    discard_worktree(project.project, str(lent.path), "", run_dir=parent_dir, root=lender_worktrees)
    assert not lent.path.exists()

    discard_worktree(project.project, str(kept.path), "", run_dir=parent_dir)
    assert kept.path.is_dir()  # confined to the parent's own worktrees/: spared


def test_engine_run_completes_when_worktree_remove_always_fails(project, monkeypatch):
    """gh-139 end-to-end: with `git worktree remove` failing on every call, a
    worktree-isolation run still merges the unit to the target and reaches
    run-complete — teardown degrades to a journaled warning instead of crashing
    the run after the work already landed."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head_before = rev_parse_head(project.project)

    def always_fail(*a, **k):
        raise verify.GitError("worktree remove boom")

    monkeypatch.setattr(verify, "worktree_remove", always_fail)

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    # the merge still landed on the target branch (main, checked out in the repo)
    assert rev_parse_head(project.project) != head_before
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    # admin entry is INTACT here (only the remove call fails), so prune's
    # branch-freeing is load-bearing: after rmtree+prune the branch is deletable
    assert not branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds and "run-complete" in kinds
    assert "worktree-teardown-degraded" in kinds


def test_engine_deferred_teardown_degrades_are_journaled(project, monkeypatch):
    """The DEFERRED (no-keep) close site must wire on_teardown_degraded too: with
    `git worktree remove` always failing, the deferral still finishes and its
    teardown degradation is journaled — so dropping the kwarg from the deferral
    call site would be caught here (only the success path is asserted E2E above)."""

    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    def always_fail(*a, **k):
        raise verify.GitError("worktree remove boom")

    monkeypatch.setattr(verify, "worktree_remove", always_fail)

    engine, _ = make_engine(
        project,
        _defer_script(project, "1-1-a"),
        policy=wt_policy(keep_failed=False, limits=_NO_DAMP),
    )
    summary = engine.run()

    assert summary.deferred == 1 and not summary.paused
    assert "worktree-teardown-degraded" in journal_kinds(engine)


def test_isolated_hook_event_gate_is_journaled(project, monkeypatch):
    """#865: a hook event the installed CLI is too old for stays out of the
    worktree's hook config, and the run journals it — a `worktree-hook-gated`
    line per provisioned unit naming the event — rather than dropping it unseen.
    The gate is a degrade, not a stop: the unit still merges.

    Ablation: delete the `on_hook_gated=` lambda at the `provision_worktree` call
    in `run_isolated` and the journal line is gone."""
    from bmad_loop import install
    from bmad_loop.adapters.profile import get_profile

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    monkeypatch.setattr(install, "cli_version", lambda profile: (2, 1, 77))
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    # the real claude profile, so provisioning registers claude's hook events
    adapter.profile = get_profile("claude")
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    entries = [e for e in engine.journal.entries() if e["kind"] == "worktree-hook-gated"]
    assert entries and all(e["story_key"] == "1-1-a" for e in entries)
    assert entries[0]["reason"].startswith("StopFailure hook not registered (claude)")
    assert "unit-merged" in journal_kinds(engine)


def test_isolated_exclude_degrade_is_journaled_and_notified(project, monkeypatch):
    """#359: `provision_worktree`'s local-exclude write is best-effort, so the sole
    caller has to give the degrade somewhere to land — otherwise a swallowed fault
    silently lets the unit's `git add -A` commit the provisioned tool files.

    The helper is patched at `worktree_flow`'s own `from .install import` binding
    (worktree_flow.py:35) — patching `install._worktree_local_exclude` would not be
    seen here.

    BOTH CHANNELS are asserted. A journal line alone will not do: the shield's
    degrade policy is to SKIP rather than widen (activating over patterns it could
    not copy would shadow the operator's own excludes), and a skip is only
    defensible if the operator finds out — a journal line nobody reads is how the
    provisioned tool files reach a story's merge unnoticed. The path is reachable
    from a transient `GitError` as well as from a write fault.

    Ablations, one per channel: delete the `on_degraded=` lambda at the
    `provision_worktree` call in `run_isolated` and both assertions fail; drop the
    `gates.notify` from `_exclude_degraded` and only the ATTENTION one does."""
    repo = project.project
    gitignore = repo / ".gitignore"
    gitignore.write_text(gitignore.read_text() + ".mcp.json\n", encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    # gitignored, so the worktree checkout lacks it and provisioning really seeds
    # it — without a seed of some kind provision_worktree short-circuits before the
    # exclude step and the wiring under test is never reached.
    (repo / ".mcp.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        worktree_flow, "_worktree_local_exclude", lambda *a, **k: "boom: read-only .git"
    )

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(worktree_seed=(".mcp.json",)),
    )
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    entry = next(e for e in engine.journal.entries() if e["kind"] == "worktree-exclude-degraded")
    assert entry["story_key"] == "1-1-a" and entry["error"] == "boom: read-only .git"
    attention = (engine.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert "worktree exclude degraded: 1-1-a" in attention
    assert "boom: read-only .git" in attention
    # the degrade is a warning, not a stop: the unit still merged back
    assert "unit-merged" in journal_kinds(engine)


def test_resume_remount_survives_discard_remove_failure(project, monkeypatch):
    """The discard fallback's prune is load-bearing: if `git worktree remove` can't
    clear a stale unit worktree on resume-restart (admin entry INTACT — the dir is
    stuck, not the entry), rmtree drops the dir but only the prune clears git's
    admin entry so `git worktree add` can re-mount at the same path. Without the
    prune the re-mount would collide and the unit would defer instead of finishing."""
    from bmad_loop.workspace import open_unit_workspace

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a")])
    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1)
    engine.state.tasks["1-1-a"] = task
    task.phase = Phase.DEV_RUNNING
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.baseline_commit = unit.baseline
    engine._save()

    # `git worktree remove` always fails, admin entry left intact → only
    # worktree_prune can free the path for the resume re-mount
    def always_fail(*a, **k):
        raise verify.GitError("worktree remove boom")

    monkeypatch.setattr(verify, "worktree_remove", always_fail)

    resumed, adapter = resume_engine(
        project,
        engine,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(),
    )
    summary = resumed.run()

    assert summary.done == 1  # re-mounted at the same path and finished
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert "worktree-open-failed" not in journal_kinds(resumed)


# ------------------------------------------------- retry recovery (issue #161)


def test_dev_retry_in_worktree_auto_recovers_instead_of_pausing(project):
    """#161: a mid-drive dev retry inside a unit worktree must auto-recover the
    disposable worktree (parking the attempt's commits on a preserve ref) even
    with rollback_on_failure OFF — never pause with in-place manual-recovery
    instructions aimed at the operator's checkout, which the attempt never
    touched. rollback_on_failure gates isolation="none" recovery only."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    engine, _ = make_engine(
        project,
        [
            wt_bad_dev(project, "1-1-a"),
            wt_dev_effect(project, "1-1-a"),
            wt_review_effect(project, "1-1-a", clean=True),
        ],
        policy=wt_policy(rollback_on_failure=False),
    )
    summary = engine.run()

    assert not summary.paused  # the old behavior: paused for manual recovery
    assert summary.done == 1
    kinds = journal_kinds(engine)
    assert "rollback-manual-required" not in kinds
    assert "rollback-auto" in kinds
    # the bad attempt's commits were parked on a recovery ref, not lost
    preserved = [e for e in engine.journal.entries() if e["kind"] == "attempt-commits-preserved"]
    assert preserved and preserved[0]["ref"].startswith("attempt-preserve/")
    # only the successful attempt's work merged to the target branch
    src = (project.project / "src.txt").read_text()
    assert "change for 1-1-a" in src and "bad attempt" not in src
    assert worktree_clean(project.project)


def test_isolated_defer_names_the_earlier_rolled_back_attempt(project):
    """#333: an isolated defer is NOT the only place a story's work can live. The
    first attempt's non-fixable retry rolled back *inside* the unit worktree and
    parked its commits on a shared `attempt-preserve/*` ref; the second attempt
    exhausts the budget and defers with its own work kept on the unit branch. Both
    survive, so the notice must name both — `status --json` already reports the ref,
    and a notice that mentioned only the branch is exactly the "hunt with
    `git log --all`" failure #333 was filed for.

    No merge line here on purpose: that ref is not fast-forwardable from
    either tree, and offering it would land a discarded attempt on the operator's
    branch.

    Ablations: drop the `if task.preserve_ref:` clause in `_defer_recovery_note`'s
    isolated arm → the both-named assertion fails; drop `preserve_ref=` from the
    isolated `story-deferred` emit → the journal assertion fails; route the isolated
    arm through the in-place tail → the no-command assertion fails."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_bad_dev(project, "1-1-a"), wt_bad_dev(project, "1-1-a")],
        policy=wt_policy(),
    )
    summary = engine.run()

    assert summary.deferred == 1 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    # falsifies the "an isolated unit parks nothing" reading: the in-worktree
    # rollback wrote a real ref, and it is reachable from the MAIN repo because
    # linked worktrees share the common git dir's ref namespace
    ref = task.preserve_ref
    assert ref and ref.startswith(("attempt-preserve/", "refs/attempt-preserve-dirty/"))
    git(project.project, "rev-parse", "--verify", ref)

    attention = (engine.run_dir / "ATTENTION").read_text()
    assert "story deferred: 1-1-a" in attention
    assert "failed work kept on branch `bmad-loop/test-run/1-1-a`" in attention
    assert f"an earlier rolled-back attempt is parked at `{ref}`" in attention
    assert "merge --no-edit" not in attention

    deferred_entry = [e for e in engine.journal.entries() if e["kind"] == "story-deferred"][-1]
    assert deferred_entry["preserve_ref"] == ref


# ------------------------------------ story-declared deferred-work closure (#234)


def _ledger_entry(paths, dw_id: str):
    from bmad_loop import deferredwork

    text = paths.deferred_work.read_text(encoding="utf-8")
    return next(e for e in deferredwork.parse_ledger(text) if e.id == dw_id)


def test_worktree_in_repo_ledger_closure_reaches_the_target_branch(project):
    """An in-repo ledger is rebased into the unit worktree, so the closure rides
    the unit's own commit and arrives on the target branch with the merge (#234)."""
    from conftest import write_ledger

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    write_ledger(project, {"DW-1": "open"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])],
    )

    summary = engine.run()

    assert summary.done == 1
    entry = _ledger_entry(project, "DW-1")
    assert entry.status.startswith("done") and not entry.open
    assert "resolution: resolved by story 1-1-a" in entry.body
    assert worktree_clean(project.project)
    # #458's carry runs here too, and finds nothing to do: `_apply_done` returns
    # None for a row that is already `done`, so `_mark_done_many` writes nothing at
    # all and no commit is attempted. That is what lets the carry be unconditional
    # rather than needing a tracked/ignored predicate.
    carried = [e for e in engine.journal.entries() if e["kind"] == "story-deferred-close-carried"]
    assert [e["dw_ids"] for e in carried] == [[]]
    assert "story-deferred-close-carry-uncommitted" not in journal_kinds(engine)
    # exactly one annotation — a second close would append a second resolution line
    assert entry.body.count("resolution:") == 1
    # ...and exactly one undo marker beside it. This line read `not in` until #286
    # made the story close REOPENABLE: the commit-boundary rollback now undoes these
    # entries through their own markers instead of restoring the whole document over
    # a concurrent writer, so the marker is permanent and rides the unit's commit to
    # the target branch like the resolution line does. A second marker here would
    # mean the carry re-closed a row the merge had already delivered — the very
    # byte-identity the carry shares `_story_close_operation_id` to preserve.
    assert entry.body.count("resolution-undo:") == 1


def test_gitignored_declared_closure_reaches_the_main_ledger(project):
    """#458 — the fourth producer in the `git add -A` family, and the one whose
    failure now reads as a SUCCESS.

    `_close_declared_deferred` writes `self.workspace.paths.deferred_work`, which
    under isolation is the unit worktree's ledger. With the ledger GITIGNORED —
    the default shape, since the ledger lives in the BMAD artifacts dir — the flip
    lands in the worktree, is skipped in silence by `finalize_commit`'s `git add
    -A` (a worktree-scoped exclude shields every seeded rel), brings nothing over
    with the merge, and dies with the worktree at `close_unit_workspace`. Nothing
    in `_carry_isolated_ledger_writes` carries it: that hook owns the harvest and
    the review-budget follow-up, both APPENDS, and a declared close is neither.

    The fixture encodes that false success: the worktree ledger ends `status: done`
    with the resolution annotation, and the journal carries `story-deferred-closed
    dw_ids=['DW-1']` with no `deferred-close-unmatched`. Without the carry the main
    checkout's ledger still reads `status: open` — the run reports a close it never
    delivered. Ablating the seed (`_ledger_seed` -> `()`) puts the pre-seed behavior
    back: the worktree ledger is ABSENT, `classify` reports the id unmatched, and the
    run journals `deferred-close-unmatched dw_ids=['DW-1']`. Louder, equally lost.

    Tracked is the contrast, not a second defect: the sibling above measures the
    same story against a TRACKED ledger and the close rides the unit commit into
    the merge — no seed is made, so no exclude shields it. The fix therefore needs
    no tracked/ignored predicate, only an idempotent carry (re-applying a close
    the merge already delivered is a no-op, exactly as
    `test_tracked_damped_followup_is_not_refiled_twice_by_the_carry` relies on).

    RED here is the last three assertions: the main checkout must end up with the
    annotation the worktree got. Everything above them holds today and must keep
    holding — the fix delivers the close, it does not stop reporting one.
    """
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    rel = project.deferred_work.relative_to(project.project).as_posix()
    # `check-ignore` is the oracle: a rule that is present is not necessarily
    # effective, and a row that reads the tracked shape by accident is vacuous.
    assert git(project.project, "check-ignore", rel).strip() == rel
    assert not verify.path_tracked(project.project, rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])],
    )

    summary = engine.run()

    # the false success, in the order an operator meets it
    assert summary.done == 1 and not summary.paused and not summary.crashed
    closed = [e for e in engine.journal.entries() if e["kind"] == "story-deferred-closed"]
    assert [e["dw_ids"] for e in closed] == [["DW-1"]]
    assert "deferred-close-unmatched" not in journal_kinds(engine)
    # the only checkout that ever held the flip is gone
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    entry = _ledger_entry(project, "DW-1")
    assert entry.status.startswith("done") and not entry.open
    assert "resolution: resolved by story 1-1-a" in entry.body


def test_leaf_symlinked_gitignored_ledger_is_seeded_at_the_configured_path(project):
    """DW-377 (was #462): a gitignored ledger that is itself a symlink to an
    in-repo gitignored target used to be seeded at the TARGET's rel, so the
    worktree's configured ledger path stayed absent, the declared close read an
    empty ledger and journaled `deferred-close-unmatched` — the #426 loop with a
    different spelling. Seeded at the configured path, the gate reads the copy.

    Ablation: restore `artifact.resolve().relative_to(...)` in `_artifact_seed` and
    `deferred-close-unmatched` comes back."""
    target_rel = "_bmad-output/ledger-store/ledger.md"
    ignore_before_commit(project, "deferred-work.md", "/_bmad-output/ledger-store/")
    target = project.project / target_rel
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.symlink_to(target)
    write_ledger(project, {"DW-1": "open"})
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert git(project.project, "check-ignore", rel).strip() == rel
    assert not verify.path_tracked(project.project, rel)
    assert not verify.path_tracked(project.project, target_rel)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})

    seen: list[bool] = []
    inner = wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])

    def effect(spec):
        seen.append(project.rebased(spec.cwd).deferred_work.is_file())
        return inner(spec)

    engine, _ = make_engine(project, [effect])
    summary = engine.run()

    assert seen == [True]
    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert "deferred-close-unmatched" not in journal_kinds(engine)
    closed = [e for e in engine.journal.entries() if e["kind"] == "story-deferred-closed"]
    assert [e["dw_ids"] for e in closed] == [["DW-1"]]
    # the existing carry delivers the close to the main ledger, through the link
    entry = _ledger_entry(project, "DW-1")
    assert entry.status.startswith("done") and not entry.open
    assert "resolution: resolved by story 1-1-a" in entry.body
    assert "isolated-ledger-writes-uncarried" not in journal_kinds(engine)


@pytest.mark.parametrize("session_appends", [True, False], ids=["session-append", "engine-only"])
def test_session_write_to_a_seeded_ledger_is_journaled_at_teardown(project, session_appends):
    """DW-375: a gitignored ledger reaches the unit only as the seeded copy, and the
    carry brings back only the writes the engine recorded. A session's own append
    is lost at teardown — warn-only, so it is journaled, not carried. The
    engine-only leg (a declared close, carried) journals nothing.

    Ablation: drop the `_warn_isolated_ledger_uncarried` call from
    `finish_publication` and the session-append leg fails."""
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    inner = wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])

    def effect(spec):
        if session_appends:
            ledger = project.rebased(spec.cwd).deferred_work
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write("\n- source_spec: spec-session.md\n  note: written by the session\n")
        return inner(spec)

    engine, _ = make_engine(project, [effect])
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    rows = [e for e in engine.journal.entries() if e["kind"] == "isolated-ledger-writes-uncarried"]
    if session_appends:
        assert len(rows) == 1
        row = rows[0]
        assert row["story_key"] == "1-1-a"
        assert row["ledger"] == str(project.deferred_work)
        assert row["dw_ids"] == []
        assert row["count"] > 0
        # warn-only: the session's block never reaches the main ledger
        assert "spec-session.md" not in project.deferred_work.read_text(encoding="utf-8")
    else:
        assert rows == []
    assert engine.state.tasks["1-1-a"].ledger_seed_text is None


def test_a_degraded_ledger_snapshot_is_journaled_at_provisioning(project, monkeypatch):
    """A provisioning snapshot read that degrades leaves the teardown check
    nothing to compare against, so the check cannot run for the unit. That is
    journaled once, at provisioning, under the same warn-only kind with
    ``stage: "snapshot"`` and the fault; the story still lands, and a read that
    recovers by teardown does not hide the gap.
    Ablation (performed): drop the provisioning `journal.append` -> FAILED (no row)."""
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    real_observe = deferredwork.observe_ledger

    def observe(path):
        if sys._getframe(1).f_code.co_name == "run_isolated":
            return None, "PermissionError: [Errno 13] Permission denied"
        return real_observe(path)

    monkeypatch.setattr(deferredwork, "observe_ledger", observe)
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    rows = [e for e in engine.journal.entries() if e["kind"] == "isolated-ledger-writes-uncarried"]
    assert [(r["story_key"], r.get("stage"), r.get("error")) for r in rows] == [
        ("1-1-a", "snapshot", "PermissionError: [Errno 13] Permission denied")
    ]
    assert rows[0]["ledger"] == str(project.deferred_work)
    assert engine.state.tasks["1-1-a"].ledger_seed_text is None


def test_an_absent_ledger_snapshot_is_not_a_fault(project, monkeypatch):
    """An absent ledger at provisioning snapshots None without a journal row: an
    absence is not a degraded read."""
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    real_observe = deferredwork.observe_ledger

    def observe(path):
        if sys._getframe(1).f_code.co_name == "run_isolated":
            return None, None
        return real_observe(path)

    monkeypatch.setattr(deferredwork, "observe_ledger", observe)
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert "isolated-ledger-writes-uncarried" not in journal_kinds(engine)


def test_real_harvest_into_a_seeded_ledger_is_not_reported_uncarried(project):
    """DW-375's harvest excuse at engine level: a pre-existing gitignored ledger is
    seeded, the dev and review sessions each file a real harvest into the seeded
    copy, and the carry re-files both into the main ledger — engine-recorded
    writes, so teardown journals no uncarried row.

    Ablation: drop the harvested-pair arm of `_uncarried_ledger_changes` and the
    harvested ids are reported."""
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY]),
            wt_review_effect(project, "1-1-a", clean=True, deferred=[_HARVEST_CARRY_LATER]),
        ],
    )

    summary = engine.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    titles = [entry.title for entry in _main_harvest_entries(project)]
    assert _HARVEST_CARRY["summary"] in titles and _HARVEST_CARRY_LATER["summary"] in titles
    assert _harvest_carry_events(engine)
    assert "isolated-ledger-writes-uncarried" not in journal_kinds(engine)


def test_session_write_to_a_tracked_ledger_rides_the_merge_unreported(project):
    """A TRACKED ledger is delivered by the checkout, so it is never seeded, the
    snapshot stays None and the teardown check never runs — correctly, since the
    session's append rides the unit commit into the merge.

    Ablation: snapshot unconditionally at provisioning (drop `if ledger_seed`) and
    the append is reported as lost although the merge delivered it."""
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    rel = project.deferred_work.relative_to(project.project).as_posix()
    assert verify.path_tracked(project.project, rel)
    inner = wt_dev_effect(project, "1-1-a", followup_review=False)

    def effect(spec):
        ledger = project.rebased(spec.cwd).deferred_work
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write("\n- source_spec: spec-session.md\n  note: written by the session\n")
        return inner(spec)

    engine, _ = make_engine(project, [effect])
    summary = engine.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert "isolated-ledger-writes-uncarried" not in journal_kinds(engine)
    assert "spec-session.md" in project.deferred_work.read_text(encoding="utf-8")


# ------------------------------------------------------- gitignored sprint board


def ignored_sprint(project, statuses: dict[str, str]) -> str:
    """Gitignore the board, then write and commit in that order — `ignored_ledger`'s
    shape (test_sweep.py) for the other seeded artifact.

    Order matters both ways: committing the rule first leaves the `git add -A` below
    with nothing to stage (empty-index commit failure), and writing the board first
    would TRACK it, which is the shape that needs no seed at all. `check-ignore` is
    the oracle — a pattern that is present is not necessarily effective.

    The deliberate opposite of `commit_sprint`, which every other row in this file
    uses: that helper tracks the board, which is precisely why #350 had no coverage.
    The `add -A` is safe here only because the rule is already in the working-tree
    .gitignore, so the board cannot be swept into the commit; a later `add -A` over
    an untracked board would be, and a baseline reset would then delete it.
    """
    ignore_before_commit(project, "sprint-status.yaml")
    write_sprint(project, statuses)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "gitignore the board")
    rel = project.sprint_status.relative_to(project.project).as_posix()
    assert git(project.project, "check-ignore", rel).strip() == rel
    assert not verify.path_tracked(project.project, rel)
    return rel


def test_gitignored_board_under_isolation_survives_verify(project):
    """#350 — the board's absence from a unit worktree is a CRASH, not a lost write.

    `git worktree add` checks out tracked files only, so a gitignored board reaches
    no unit; `_post_dev_state_sync` then advances `self.workspace.paths.sprint_status`
    — that missing file — where `sprintstatus.advance` returns None in silence, and
    `verify_dev` reads the SAME missing file through `story_status`, where
    `sprintstatus.load` raises `SprintStatusError`. cli, operatoractions and the TUI
    all catch that class; engine.py and verify.py do not, so it escapes to `run()`'s
    catch-all and the story takes the whole run down with it.

    Seeding the board removes that structurally: the gate reads the orchestrator's
    own write. Ablating the seed (`_board_seed` -> `()`) puts the pre-fix behavior
    back — `summary.crashed`, `state.crash_error` naming `SprintStatusError`.

    Scoped to no-crash plus a passing verify ON PURPOSE. The worktree copy is
    canonical for the duration of the story (#350's maintainer decision) and the
    main board is advanced separately, by the post-merge carry — which has its own
    rows below. Keeping the two halves on separate oracles is what lets an ablation
    of either redden only its own.
    """
    rel = ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    # crash_error first: it is the field that NAMES the exception class, so an
    # ablation of the seed reddens this row with `SprintStatusError` in the failure
    # message rather than a bare `crashed=True` that any fault would produce.
    assert engine.state.crash_error is None and not summary.crashed
    assert summary.done == 1 and not summary.paused
    assert engine.state.tasks["1-1-a"].phase == Phase.DONE
    # the seed was delivered, not merely requested: an undelivered or no-op seed
    # entry names itself in one of these two journals.
    seeded = [
        e
        for e in engine.journal.entries()
        if e["kind"] in ("worktree-seed-skipped", "worktree-seed-dropped")
        and rel in e.get("entries", [])
    ]
    assert seeded == []
    # the unit's work landed and the board stayed the orchestrator's own file
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not verify.path_tracked(project.project, rel)
    assert worktree_clean(project.project)
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def _board_carry_events(engine, kind="board-advance-carried"):
    return [e for e in engine.journal.entries() if e["kind"] == kind]


def _sprint_carry_commits(project) -> list[str]:
    """Every commit the board carry authored, by subject. Empty is the assertion
    that ``commit_paths`` found nothing to commit — a claim `worktree_clean` alone
    cannot make, since a carry that DID commit also leaves a clean tree."""
    subjects = git(project.project, "log", "--format=%s").splitlines()
    return [s for s in subjects if s.startswith("chore(sprint-status)")]


def test_done_isolated_unit_carries_its_board_advance_after_merge(project):
    """#350's carry half: the story's advance reaches the MAIN board.

    The advance lands on the seeded worktree board, which is shielded from the
    unit's `git add -A` with every other seeded rel, so nothing about it rides the
    merge. Without the carry the main board keeps the story at `ready-for-dev` —
    inside ACTIONABLE_STATUSES — and `_pick_next`, which reads the MAIN board, hands
    finished work back to the next run.

    The `board-advance-carry-uncommitted` row is the expected outcome here, not a
    fault: `git add` refuses an ignored pathspec with rc 1 every time, which is why
    the carry commits best effort. The status on disk is the value.
    """
    rel = ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.done == 1 and task.phase == Phase.DONE and not summary.crashed
    assert task.board_advance_intended == "done"
    assert task.isolated_ledger_carried
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    assert [(e["target"], e["status"]) for e in _board_carry_events(engine)] == [("done", "done")]
    assert len(_board_carry_events(engine, "board-advance-carry-uncommitted")) == 1
    # the carry writes the board, never tracks it: an ignored path stays ignored
    assert not verify.path_tracked(project.project, rel)
    assert _sprint_carry_commits(project) == []
    assert worktree_clean(project.project)


def test_awaiting_operator_isolated_unit_carries_its_board_advance(project):
    """A park is the other terminal `_post_dev_state_sync` records, and
    `integrate_unit` merges it beside DONE — so it carries beside DONE too.

    `awaiting-operator` sits immediately below `done` in STATUS_ORDER, so this is an
    ordinary forward advance the later `bmad-loop confirm` finishes.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                final_status="awaiting-operator",
                followup_review=False,
                operator_actions=["publish the DNS record"],
            )
        ],
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.awaiting_operator == 1 and task.phase == Phase.AWAITING_OPERATOR
    assert task.board_advance_intended == "awaiting-operator"
    assert task.isolated_ledger_carried
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "awaiting-operator"
    assert [(e["target"], e["status"]) for e in _board_carry_events(engine)] == [
        ("awaiting-operator", "awaiting-operator")
    ]


def test_review_demotion_under_isolation_carries_the_park_to_the_main_board(project):
    """DW-383 under worktree isolation: the dev leg finalizes `done` (the unit's
    seeded board -> done), then a review pass finalizes the spec at
    `awaiting-operator` with actions and leaves the board alone. Under
    `on_review_demotion = "park"` the unit board regresses through the allowlisted
    pair, `board_advance_intended` follows it, the unit merges, and
    `_carry_board_advance` carries `awaiting-operator` — not `done` — to the MAIN
    (gitignored) board."""
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    actions = ["publish the DNS record"]

    def demote(spec):
        wt = project.rebased(spec.cwd)
        sp = wt.implementation_artifacts / "spec-1-1-a.md"
        baseline = _spec_baseline(sp)
        write_spec(sp, "awaiting-operator", baseline, operator_actions=actions)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": "1-1-a",
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "status": "awaiting-operator",
                "followup_review_recommended": False,
                "escalations": [],
            },
        )

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), demote],
        policy=replace(wt_policy(), operator=OperatorPolicy(on_review_demotion="park")),
    )

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.awaiting_operator == 1 and task.phase == Phase.AWAITING_OPERATOR
    assert task.operator_actions == actions
    assert task.board_advance_intended == "awaiting-operator"
    assert "unit-merged" in [e["kind"] for e in engine.journal.entries()]
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "awaiting-operator"
    assert [(e["target"], e["status"]) for e in _board_carry_events(engine)] == [
        ("awaiting-operator", "awaiting-operator")
    ]


def test_board_carry_refuses_a_board_replaced_by_a_directory(project, monkeypatch):
    """DW-237 at `_carry_board_advance`, the one guarded site whose family is
    `"store"` rather than `"ledger"`: the family names the validation POLICY, not the
    file's role — `"ledger"` is the leg that additionally asks
    `deferredwork.read_for_write`, and a board wants only "a regular file is there".

    Staged as a REPLACEMENT for the reason `_replace_with_a_directory` states, and
    here the code says so itself: the method's own `is_file()` pre-check refuses a
    board that was a directory all along, so what remains is the window that check
    leaves open — the #686 TOCTOU its comment names. The `target` field rides the row
    beside `refuse_cause`, as it does on all four of this method's sibling records.

    Ablation: delete this site's `refusal` branch and this reds on both HEAD
    assertions — `swept-in.txt` lands under a `chore(sprint-status):` message."""
    from bmad_loop import engine as engine_module

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    head = git(project.project, "rev-parse", "HEAD")
    engine, _ = make_engine(project, [])
    task = StoryTask(story_key="1-1-a", epic=1, board_advance_intended="done")
    engine.state.tasks[task.story_key] = task
    real_advance = engine_module.sprint_advance

    def advance_then_replace(board, *a, **kw):
        landed = real_advance(board, *a, **kw)
        _replace_with_a_directory(board)
        return landed

    monkeypatch.setattr(engine_module, "sprint_advance", advance_then_replace)

    engine._carry_board_advance(task)

    [refused] = _rows(engine, "board-advance-carry-refused")
    assert refused["refuse_cause"] == "target-not-a-file" and refused["target"] == "done"
    assert "error" not in refused
    assert _rows(engine, "board-advance-carry-uncommitted") == []
    assert git(project.project, "rev-parse", "HEAD") == head
    assert "swept-in.txt" not in git(project.project, "ls-files")
    assert _sprint_carry_commits(project) == []
    # the advance itself happened and is still reported: only the commit was withheld
    assert [(e["target"], e["status"]) for e in _board_carry_events(engine)] == [("done", "done")]


def test_tracked_board_carry_is_a_no_op_that_still_reports_itself(project):
    """The common shape: a TRACKED board needs no carry and must not get a commit.

    The worktree's advance is an ordinary modification of a tracked file, which no
    ignore rule masks, so it rides the unit commit through the merge and the main
    board is already at the target when the carry runs. `advance` then returns the
    current status without writing, `commit_paths` finds nothing to commit, and
    `board-advance-carried` names a status the carry did not itself write — an
    ordinary outcome, and the reason the journal carries the landed status rather
    than a wrote/did-not flag it cannot honestly produce.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])

    summary = engine.run()

    assert summary.done == 1 and not summary.crashed
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    assert [(e["target"], e["status"]) for e in _board_carry_events(engine)] == [("done", "done")]
    # nothing to commit and nothing refused: the merge already delivered the flip
    assert _board_carry_events(engine, "board-advance-carry-uncommitted") == []
    assert _sprint_carry_commits(project) == []
    assert worktree_clean(project.project)


# `advance` cannot report whether it WROTE — a never-regress echo returns the target
# too, which is why the row above is a legitimate ("done", "done"). It can report that
# the row did not REACH the target, and these two rows are that answer's two shapes.
# Both matter because the run tears down the worktree holding the advanced copy on the
# strength of the carry's record: latched as carried, the advance is lost AND the
# journal says it landed. Ablation for the first: drop the `_at_or_past` guard and it
# fails on the `board-advance-carried` assertion, the false success it exists to stop.
# The second is a raised `SprintStatusWriteRefused` since #842; its rows name their own.


def test_board_carry_over_a_vanished_main_row_is_not_journalled_as_carried(project):
    """Shape one: `advance` returns `None` because the story's row is gone. Reachable
    while an isolated session runs — the worktree holds its own seeded copy, so the
    story completes normally and only the carry finds nothing to write to.

    The ROW rather than the whole FILE, and a second row left standing: a main board
    that is missing outright — or left with an empty `development_status` — raises
    `SprintStatusError` out of `advance` itself, which ends the run over the carry's
    shoulder and proves nothing about the carry's own record. `1-1-b` is parked at
    `done` so it holds the map open without being actionable."""
    ignored_sprint(project, {"1-1-a": "ready-for-dev", "1-1-b": "done"})
    inner = wt_dev_effect(project, "1-1-a", followup_review=False)

    def effect(spec):
        result = inner(spec)
        board = project.sprint_status  # the MAIN board, not the worktree's
        kept = [
            ln
            for ln in board.read_text(encoding="utf-8").splitlines(keepends=True)
            if "1-1-a" not in ln
        ]
        board.write_text("".join(kept), encoding="utf-8")
        return result

    engine, _ = make_engine(project, [effect])

    summary = engine.run()

    assert summary.done == 1 and not summary.crashed
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") is None  # premise
    assert _board_carry_events(engine) == []  # no success filed for a carry that isn't
    assert [
        (e["target"], e["status"])
        for e in _board_carry_events(engine, "board-advance-carry-failed")
    ] == [("done", None)]
    assert _sprint_carry_commits(project) == []


def test_board_carry_that_cannot_rewrite_the_row_is_not_journalled_as_carried(project):
    """Shape two, and the one a `None` check alone would miss: the row is THERE and
    `advance` cannot move it. `story_status` resolves a quoted key through a full
    YAML parse and the line edit then refuses it, which `advance` raises as
    `SprintStatusWriteRefused` (#842). The carry is best effort, so it journals the
    failure with the row's status and the writer's reason token, commits nothing,
    and the run finishes.

    Ablation: drop the `except SprintStatusWriteRefused` arm in
    `_carry_board_advance` and the refusal ends the run as a crash."""
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    inner = wt_dev_effect(project, "1-1-a", followup_review=False)

    def effect(spec):
        result = inner(spec)
        board = project.sprint_status
        text = board.read_text(encoding="utf-8").replace("1-1-a:", '"1-1-a":')
        board.write_text(text, encoding="utf-8")
        return result

    engine, _ = make_engine(project, [effect])

    summary = engine.run()

    assert summary.done == 1 and not summary.crashed
    assert _board_carry_events(engine) == []
    assert [
        (e["target"], e["status"], e["refuse_cause"])
        for e in _board_carry_events(engine, "board-advance-carry-failed")
    ] == [("done", "ready-for-dev", "key-not-plain")]
    # the premise, stated: the row is readable and still did not move
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"
    assert _sprint_carry_commits(project) == []


def test_replayed_board_carry_journals_a_refused_row_without_crashing_the_resume(project):
    """The same refusal on the replay leg, where an escape is worst: the carry runs
    from `_replay_unlatched_ledger_carries` before `_loop()`, so a raise there would
    end every resume of the run. The main board's row is reformatted to a quoted key
    while the host is down; the resume journals `board-advance-carry-failed` with the
    reason token, files no success, commits nothing, and finishes.

    Ablation: drop the `except SprintStatusWriteRefused` arm in
    `_carry_board_advance` and the resume crashes on the replay."""
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed
    assert load_state(engine.run_dir).tasks["1-1-a"].board_advance_intended == "done"
    board = project.sprint_status
    board.write_text(
        board.read_text(encoding="utf-8").replace("1-1-a:", "'1-1-a':"), encoding="utf-8"
    )
    before = board.read_bytes()

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert not summary.crashed and not summary.paused and summary.done == 1
    assert adapter.sessions == []  # replayed, not re-driven
    assert _board_carry_events(resumed) == []
    assert [
        (e["target"], e["status"], e["refuse_cause"])
        for e in _board_carry_events(resumed, "board-advance-carry-failed")
    ] == [("done", "ready-for-dev", "key-not-plain")]
    assert board.read_bytes() == before
    assert _sprint_carry_commits(project) == []


def test_board_carry_ownership_proof_fails_closed_on_a_refused_head_row(project):
    """`_board_carry_holds_only_this_advance` recomputes the intended board from
    HEAD through `advanced_bytes`. For a HEAD row the writer refuses there is no
    intended board: no `advance` can produce one. Before #842 `advanced_bytes`
    handed HEAD's bytes back unchanged, and an untouched board compared equal —
    ownership of an advance that never happened. The proof must answer False.

    Ablations: (1) drop `SprintStatusError` from the method's `except` tuple and
    the refusal escapes the probe; (2) make `advanced_bytes` return `source` on a
    refusal, the pre-#842 echo, and the untouched board is accepted (True)."""
    board = project.sprint_status
    board.write_text(
        "development_status:\n  epic-1: in-progress\n  '1-1-a': ready-for-dev\n",
        encoding="utf-8",
    )
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "sprint")
    engine, _ = make_engine(project, [])

    assert not engine._board_carry_holds_only_this_advance(board, "1-1-a", "done")


def test_crashed_post_merge_board_advance_replays_from_its_record(project):
    """The merge-to-carry window, for the payload that reaches it most often.

    A generic story usually records a board advance and NOTHING else, so the resume
    pass reaches it only because the eligibility disjunct names this field — the
    strand the comment above that disjunct warns about, on the ordinary case rather
    than a rare one.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    # durable, and the ONLY payload that can reach the carry for this story
    assert crashed.board_advance_intended == "done"
    assert not crashed.harvested_deferrals
    assert not crashed.story_closes_intended and not crashed.bundle_closes_intended
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert adapter.sessions == []  # replayed, not re-driven
    assert "resume-ledger-carry" in journal_kinds(resumed)
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


def test_replayed_board_carry_leaves_an_operators_edit_out_of_its_commit(project):
    """#618's carry hazard, on the one leg its merge pre-flight cannot reach.

    `merge_local` refuses a stray on a protected artifact BEFORE it merges, and that
    refusal is the whole of what keeps `_carry_board_advance`'s pathspec commit from
    taking bytes the run never wrote. `_replay_unlatched_ledger_carries` skips it:
    a unit whose `unit-merged` was already journaled and whose torn-down source the
    target already holds (`_ordinary_completion_holds`) falls straight through to the
    carry with no merge — and therefore no pre-flight — in front of it. The operator's window is the
    crash itself: the host is down, they edit their own checkout, the run comes back.

    `unit-merged` in the crashed run's journal is that leg's precondition and is
    asserted rather than assumed. Without it the resume takes the OTHER branch,
    re-runs the merge, and the pre-flight would have caught the edit after all —
    which is exactly how this row stays disjoint from #618's own witnesses.

    A tracked board's flip rides the merge, so by the time the carry runs it has
    nothing of its own left to write: every byte its commit could take belongs to
    somebody else. That is asserted too, because it is what makes the sweep total
    rather than partial.

    The last assertions read git HISTORY, not the working tree, for the reason
    `_committed_versions` exists: a pathspec carry that swept the edit in leaves the
    tree clean and the file's bytes unchanged on disk, so "the edit is still there"
    passes in the unsafe outcome just as well as in the safe one.
    """
    marker = "# operator: reopened locally, do not ship\n"
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    board = project.sprint_status
    rel = board.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed
    assert "unit-merged" in journal_kinds(engine)
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    assert crashed.board_advance_intended == "done"
    assert sprintstatus.story_status(board, "1-1-a") == "done"
    assert rel not in verify.dirty_paths(project.project)

    board.write_text(board.read_text(encoding="utf-8") + marker, encoding="utf-8")
    before = board.read_text(encoding="utf-8")

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed
    # The DAMAGE assertions lead, so that an ablation of the guard reddens this row on
    # the operator's bytes reaching a commit and not on a journal kind going missing.
    # Non-empty first: `any()` over an empty history is False, so a read that found no
    # commits at all would pass the next line for the wrong reason.
    versions = _committed_versions(project, rel)
    assert versions and not any(marker.strip() in v for v in versions)
    assert not any(
        "chore(sprint-status)" in s for s in git(project.project, "log", "--format=%s").splitlines()
    )
    # refused, never repaired: the operator's bytes and the row's status both survive
    assert board.read_text(encoding="utf-8") == before
    assert sprintstatus.story_status(board, "1-1-a") == "done"
    kinds = journal_kinds(resumed)
    assert "resume-ledger-carry" in kinds and "board-advance-carry-foreign-dirt" in kinds


def test_replayed_board_carry_refuses_before_it_overwrites_an_operators_row_edit(project):
    """The same hazard on the one row the commit proof cannot be asked about in time:
    the story's own.

    That proof guards the COMMIT, and `sprint_advance` runs first — so for this row it
    arrives after the evidence it would have judged is already overwritten, and then
    agrees, the board holding exactly HEAD's bytes plus this advance because that is
    what `advance` just made of them. Refusing the commit at that point saves nothing
    either: the operator's status is gone from disk, which is the value `_pick_next`
    reads and the value the next run schedules from. Hence a row check BEFORE the
    write, additive to the proof that still guards every other row.

    The reopened status is `awaiting-operator` for two independent reasons. It sits
    BELOW `done` in STATUS_ORDER, so `advance` really writes over it rather than
    handing back the never-regress echo a same-or-later status would — no write, no
    hazard, nothing to pin. And it is outside ACTIONABLE_STATUSES, so the resumed
    engine does not re-pick the story and drive a MockAdapter with no sessions left.

    `before` is captured AFTER the operator's write, so the row asserts survival of
    exactly their bytes and stays indifferent to how the board happens to be
    serialized. Ablation: drop the pre-advance check and the row is `done` on disk
    with `board-advance-carried` filed over it.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    board = project.sprint_status
    rel = board.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed
    assert "unit-merged" in journal_kinds(engine)
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    assert crashed.board_advance_intended == "done"
    # the tracked flip rode the merge, so HEAD already holds the target this carry
    # would re-apply: whatever the row says now, somebody else put there.
    assert sprintstatus.story_status(board, "1-1-a") == "done"
    assert rel not in verify.dirty_paths(project.project)

    set_sprint(project, "1-1-a", "awaiting-operator")
    before = board.read_bytes()

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed
    # The DAMAGE assertions lead: an ablation must redden on the operator's status
    # being overwritten, not on a journal kind going missing.
    assert sprintstatus.story_status(board, "1-1-a") == "awaiting-operator"
    assert board.read_bytes() == before
    kinds = journal_kinds(resumed)
    assert "board-advance-carry-foreign-dirt" in kinds
    # nothing was written, so the event that says the status is on disk would lie
    assert "board-advance-carried" not in kinds
    assert _sprint_carry_commits(project) == []


def test_replayed_board_carry_still_commits_a_crashed_passs_own_advance(project):
    """The regression the row above could cause, and why the guard compares BYTES
    rather than refusing on dirt.

    A pass that advanced the board and died before its commit leaves that advance as
    uncommitted dirt on exactly the path the guard watches — and finishing it is what
    the replay leg is for. A guard that refused on dirt alone would strand it: the
    row's status would keep being right on disk and wrong in every commit, for ever.

    So the state is built, not raced for, and built through `sprintstatus.advance` —
    the same call the carry itself makes — so the bytes under test are the carry's own
    and not a hand-rolled imitation of them. HEAD is moved below the target first,
    because that is what makes the advance a real write rather than the never-regress
    echo a merged tracked board gives.

    Green with the guard ablated as well as with it in place: this row exists to pin
    that the guard costs nothing here, so it is deliberately NOT part of the ablation
    set. The row above is.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    board = project.sprint_status
    rel = board.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed
    assert "unit-merged" in journal_kinds(engine)
    assert not load_state(engine.run_dir).tasks["1-1-a"].isolated_ledger_carried

    # HEAD below the target, so the carry has real work; then the dead pass's own
    # write on top of it, uncommitted — the exact shape a crash leaves behind.
    set_sprint(project, "1-1-a", "ready-for-dev")
    git(project.project, "commit", "-q", "-m", "operator reopens the row", "--", rel)
    sprintstatus.advance(board, "1-1-a", "done")
    assert rel in verify.dirty_paths(project.project)

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed
    # As above, the substantive assertions lead: a guard that refused on dirt alone
    # has to redden this row on the carry never reaching a commit, not on a journal
    # kind. Non-empty first, for the reason the sibling row spells out.
    versions = _committed_versions(project, rel)
    assert versions and "1-1-a: done" in versions[0]
    assert any(
        s == "chore(sprint-status): carry 1-1-a to done"
        for s in git(project.project, "log", "--format=%s").splitlines()
    )
    assert rel not in verify.dirty_paths(project.project)
    assert sprintstatus.story_status(board, "1-1-a") == "done"
    kinds = journal_kinds(resumed)
    assert "board-advance-carried" in kinds
    assert "board-advance-carry-foreign-dirt" not in kinds
    assert "board-advance-carry-uncommitted" not in kinds


def test_replayed_board_carry_with_a_deleted_board_journals_failed_not_a_crash(project):
    """A tracked board DELETED while the host was down, on the replay leg — the
    shape where the carry's own docstring promise (`board-advance-carry-failed`
    for "a board that is gone") and its probes' behavior used to disagree.

    Deletion is dirt (` D` in `dirty_paths`), so it turns proving ON — and the
    pre-advance row probe's live read (`sprint_story_status` → `load`) RAISES
    `SprintStatusError` over a missing file, where `advance`, whose behavior the
    no-catch rationale was written against, returns None. That raise escaped
    `_replay_unlatched_ledger_carries` (which catches only `RunPaused`), so every
    resume died before `_loop()` — the one caller every resume runs through, on a
    shape a retry cannot repair. The carry now refuses a missing board up front,
    on the journal row already named for it.

    Driven through `_replay_unlatched_ledger_carries` itself so the raise, when
    the guard is ablated, is the failure graded — a full `resumed.run()` would
    also trip over the missing board in `_pick_next` and muddy the axis.

    Ablation: drop the `board.is_file()` guard and this row dies on
    `SprintStatusError: sprint status file not found` at the replay call — the
    measured pre-fix behavior — while the foreign-dirt and own-advance siblings
    above stay green, their boards being present in every scene."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    board = project.sprint_status
    rel = board.relative_to(project.project).as_posix()
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed
    assert "unit-merged" in journal_kinds(engine)
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    assert crashed.board_advance_intended == "done"

    board.unlink()  # the operator's window is the crash itself
    assert verify.dirty_paths(project.project).get(rel, "").strip() == "D"  # proving turns ON

    resumed, _ = resume_engine(project, engine)
    resumed._replay_unlatched_ledger_carries()  # must not raise

    kinds = journal_kinds(resumed)
    assert "board-advance-carry-failed" in kinds
    assert "board-advance-carried" not in kinds
    assert not board.exists()  # refused, never recreated or half-written


def test_board_advance_carried_twice_by_a_crash_before_its_latch_is_a_no_op(project):
    """The carry-to-latch window: the resume replays a carry that already ran.

    That is safe for the board because `advance` never regresses — the second
    application reads `done` and returns it unwritten. This is the window that pins
    call-site latching: a latch moved inside the hook would already be durable here
    and the resume would never replay at all.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="carry")

    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    # the carry itself completed before the host died
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    before = project.sprint_status.read_bytes()

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert "resume-ledger-carry" in journal_kinds(resumed)
    # byte-identical: a re-applied advance rewrites nothing, comments included
    assert project.sprint_status.read_bytes() == before
    assert [(e["target"], e["status"]) for e in _board_carry_events(resumed)] == [
        ("done", "done"),
        ("done", "done"),
    ]
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


@pytest.mark.parametrize(
    ("final_status", "phase", "actions"),
    [
        ("done", Phase.DONE, None),
        ("awaiting-operator", Phase.AWAITING_OPERATOR, ["publish the DNS record"]),
    ],
)
def test_unmerged_built_unit_is_re_merged_once_on_resume(project, final_status, phase, actions):
    """DW-385: a unit saved BUILT before its merge started is merged on resume.

    `_finalize_commit_phase` persists BUILT, then `integrate_unit` merges and moves
    it to its landing phase. A host lost between the two leaves a finished commit
    on the still-mounted unit branch and no `unit-merge-started` row. The replay used to skip it (only a bundle
    integrated there), and the resumed run's GC then force-discarded the worktree
    AND the branch, stranding the work. The resume now runs the first-integration
    merge from `commit_sha`, then the board carry.

    Idempotence is graded across a second resume: the first one is killed in the
    merge-to-carry window, so the second finds the `unit-merged` row and carries
    without merging again — one started row and one merged row across all three
    processes.

    Ablation: restore the `if not publication_pending: continue` skip and the first
    resume finishes with the commit off the target and the board at
    `ready-for-dev`.

    The board is gitignored so only the carry can advance it on main — a tracked
    board would ride the unit commit through the merge and hide the carry.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    effect = wt_dev_effect(
        project,
        "1-1-a",
        final_status=final_status,
        followup_review=False,
        operator_actions=actions,
    )
    engine, _ = make_engine(project, [effect])
    crash_at_merge_back(engine, after="commit")

    assert engine.run().crashed
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.BUILT and crashed.landing_phase == phase
    assert not crashed.isolated_ledger_carried
    assert crashed.commit_sha and crashed.board_advance_intended == final_status
    assert Path(crashed.worktree_path).is_dir()
    kinds = journal_kinds(engine)
    assert "unit-merge-started" not in kinds and "unit-merged" not in kinds
    assert not verify.is_ancestor(project.project, crashed.commit_sha, "main")

    first, _ = resume_engine(project, engine)
    crash_at_merge_back(first, after="merge")
    assert first.run().crashed
    # the merge ran from the recorded commit; the carry was cut short
    assert verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"

    second, _ = resume_engine(project, first)
    summary = second.run()

    assert not summary.crashed and not summary.paused
    assert (summary.done, summary.awaiting_operator) == ((1, 0) if actions is None else (0, 1))
    assert verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == final_status
    assert load_state(second.run_dir).tasks["1-1-a"].isolated_ledger_carried
    kinds = journal_kinds(second)
    assert kinds.count("unit-merge-started") == 1
    assert kinds.count("unit-merged") == 1
    assert "resume-ledger-carry" in kinds
    assert [(e["target"], e["status"]) for e in _board_carry_events(second)] == [
        (final_status, final_status)
    ]


def _clear_carry_payload(task: StoryTask) -> None:
    """Reset every carry-payload field the replay gate reads to its `StoryTask`
    default, so only the BUILT bypass can admit the unit."""
    task.harvested_deferrals = []
    task.bundle_closes_intended = []
    task.story_closes_intended = []
    task.board_advance_intended = None
    task.ticket_done_pending = False
    task.ticket_commit_pending = False
    task.ticket_park_pending = ""


def test_built_unit_without_ledger_writes_integrates_once_on_resume(project):
    """A BUILT unit that recorded no ledger write still integrates on resume.

    Its code exists only on its unit branch, so the replay pass must merge it
    whatever its carry payload: the payload gate used to `continue` on an empty
    one, and the resumed run's GC then discarded the branch with the work on it.
    A tracked board rides the unit commit, and the crashed state is stripped of
    every payload field.

    Ablation: dropping the `task.phase is not Phase.BUILT and` bypass from the
    replay pass's payload gate does NOT fail this test — the recorded commit, the
    absent `unit-merged` row and the still-mounted worktree satisfy the gate's
    landing-owed clause on their own. The bypass is pinned by
    `test_built_unit_without_ledger_writes_and_a_removed_worktree_replays_on_resume`.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="commit")
    assert engine.run().crashed

    state = load_state(engine.run_dir)
    crashed = state.tasks["1-1-a"]
    assert crashed.phase == Phase.BUILT and crashed.commit_sha
    _clear_carry_payload(crashed)
    save_state(engine.run_dir, state)

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert not summary.crashed and not summary.paused
    kinds = journal_kinds(resumed)
    assert "resume-integrate" in kinds
    assert kinds.index("resume-integrate") < kinds.index("unit-merged")
    assert kinds.count("unit-merge-started") == 1
    assert kinds.count("unit-merged") == 1
    final = load_state(resumed.run_dir)
    task = final.tasks["1-1-a"]
    assert task.phase == Phase.DONE and task.isolated_ledger_carried
    assert verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert final.integration_queue == [] and final.integration_cursor == 1


def test_built_unit_without_ledger_writes_and_a_removed_worktree_replays_on_resume(project):
    """A BUILT unit with no carry payload and no mount is still the replay
    pass's to integrate, so the replay — not the run-end drain — reports the
    missing source. Its landing-owed clause needs the mount, so only the BUILT
    bypass admits this unit.

    Ablation: drop the `task.phase is not Phase.BUILT and` bypass from the replay
    pass's payload gate and `resume-integrate` is absent (the run-end drain's
    reopen escalates instead), so this FAILS.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="commit")
    assert engine.run().crashed

    state = load_state(engine.run_dir)
    crashed = state.tasks["1-1-a"]
    assert crashed.phase == Phase.BUILT and crashed.commit_sha
    _clear_carry_payload(crashed)
    save_state(engine.run_dir, state)
    git(project.project, "worktree", "remove", "--force", crashed.worktree_path)

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.paused and summary.escalated == 1 and summary.done == 0
    assert "gone or unopenable" in summary.paused_reason
    kinds = journal_kinds(resumed)
    assert kinds.index("resume-integrate") < kinds.index("story-escalated")
    assert "unit-merge-started" not in kinds
    assert not verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert git(project.project, "rev-parse", crashed.branch).strip() == crashed.commit_sha


def test_built_unit_merged_before_host_loss_is_not_merged_again(project):
    """A host lost after the merge but before the post-carry save leaves BUILT
    with `unit-merged` on disk. The replay finishes it from that evidence —
    carry, landing phase — and never merges a second time.

    The in-process crash in the merge-to-carry window persists DONE (the
    in-memory advance rides the crash save), so the persisted phase is rewritten
    to BUILT to model the real host loss.

    Ablation: drop `Phase.BUILT` from the replay pass's phase gate and the unit
    stays BUILT for the run-end drain, which re-merges or pauses: this FAILS.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="merge")
    assert engine.run().crashed

    state = load_state(engine.run_dir)
    crashed = state.tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    crashed.phase = Phase.BUILT
    save_state(engine.run_dir, state)
    assert verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert not summary.crashed and not summary.paused and summary.done == 1
    kinds = journal_kinds(resumed)
    assert kinds.count("unit-merge-started") == 1
    assert kinds.count("unit-merged") == 1
    task = load_state(resumed.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.DONE and task.isolated_ledger_carried
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"


def test_crash_between_built_and_integration_persists_the_queue(project):
    """The BUILT save is the durable hand-off to the integration lane: the unit
    is stamped with its dispatch order and queued, its worked-time clock is
    closed, and its commit and worktree survive the crash. The resume drains the
    queue and raises the cursor to the unit's dispatch order."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="commit")
    assert engine.run().crashed

    state = load_state(engine.run_dir)
    crashed = state.tasks["1-1-a"]
    assert crashed.phase == Phase.BUILT
    assert crashed.dispatch_seq == 1
    assert state.integration_queue == ["1-1-a"] and state.integration_cursor == 0
    assert crashed.worked_since is None
    assert crashed.commit_sha
    assert Path(crashed.worktree_path).is_dir()

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1
    final = load_state(resumed.run_dir)
    assert final.integration_queue == [] and final.integration_cursor == 1


def test_legacy_done_unmerged_state_still_integrates_on_resume(project):
    """A state written before the BUILT phase existed: the unit was saved DONE
    before its merge, with no dispatch order and no integration queue on disk.
    The DW-385 first-integration merge still lands it once and carries the board.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="commit")
    assert engine.run().crashed

    state_file = engine.run_dir / "state.json"
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    del raw["integration_queue"]
    del raw["integration_cursor"]
    legacy = RunState.from_dict(raw)
    task = legacy.tasks["1-1-a"]
    assert task.phase == Phase.BUILT and task.commit_sha
    task.phase = Phase.DONE
    task.dispatch_seq = None
    assert legacy.integration_queue == [] and legacy.integration_cursor == 0
    save_state(engine.run_dir, legacy)

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert not summary.crashed and not summary.paused and summary.done == 1
    assert journal_kinds(resumed).count("unit-merged") == 1
    assert verify.is_ancestor(project.project, task.commit_sha, "main")
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    final = load_state(resumed.run_dir).tasks["1-1-a"]
    assert final.phase == Phase.DONE and final.isolated_ledger_carried


def _lane_seam(project, tasks: list[StoryTask], queue: list[str]):
    """An isolated engine with hand-built lane state and integration replaced by
    a recorder that only advances the task: no git, no worktree on disk."""
    engine, _ = make_engine(project, [])
    for task in tasks:
        engine.state.tasks[task.story_key] = task
    engine.state.integration_queue = list(queue)
    integrated: list[str] = []

    def record(task: StoryTask, _unit) -> None:
        integrated.append(task.story_key)
        advance(task, task.landing_phase)

    engine._integrate_unit = record
    engine._reopen_unit = lambda _task: object()
    return engine, integrated


def _held_rows(engine) -> list[dict]:
    return [e for e in engine.journal.entries() if e["kind"] == "integration-held"]


def test_lane_holds_a_built_unit_behind_an_unfinished_head(project):
    """Integration is strictly head-first in dispatch order: a BUILT unit behind
    a head still building waits, and the hold is journaled once per distinct
    (head, waiting) set. Once the head reaches a terminal phase both retire, and
    only the BUILT one is integrated.

    Ablation: replace the head-of-line `return` with a pop-and-`continue` and `b`
    integrates while `a` is unfinished: this FAILS.
    """
    a = StoryTask(story_key="a", epic=1, phase=Phase.DEV_VERIFY, dispatch_seq=1)
    b = StoryTask(story_key="b", epic=1, phase=Phase.BUILT, dispatch_seq=2, worktree_path="unused")
    engine, integrated = _lane_seam(project, [a, b], ["a", "b"])

    assert engine._integration_lane_step() == []
    assert engine._integration_lane_step() == []
    assert integrated == []
    assert engine.state.integration_queue == ["a", "b"]
    held = _held_rows(engine)
    assert len(held) == 1
    assert held[0]["head_key"] == "a" and held[0]["head_phase"] == str(Phase.DEV_VERIFY)
    assert held[0]["waiting"] == ["b"]

    a.phase = Phase.ESCALATED
    assert engine._integration_lane_step() == ["a", "b"]
    assert integrated == ["b"]
    assert engine.state.integration_queue == []
    assert engine.state.integration_cursor == 2
    assert b.phase == Phase.DONE


def test_lane_step_limit_retires_one_head_and_leaves_the_rest_queued(project):
    """``limit=1`` integrates and retires only the head, leaving both BUILT units
    behind it unmerged and queued for the next step; the default (no limit)
    still drains the lane in one call, retiring both.

    Ablations (performed): ignore ``limit`` in the loop condition — `b` and `c`
    are integrated by the first call and this FAILS; default ``limit`` to 1 —
    the call without a limit retires only `b` and this FAILS."""
    tasks = [
        StoryTask(story_key=k, epic=1, phase=Phase.BUILT, dispatch_seq=n, worktree_path="unused")
        for n, k in enumerate(("a", "b", "c"), start=1)
    ]
    engine, integrated = _lane_seam(project, tasks, ["a", "b", "c"])

    assert engine._integration_lane_step(limit=1) == ["a"]
    assert integrated == ["a"]
    assert engine.state.integration_queue == ["b", "c"]
    assert engine.state.integration_cursor == 1
    assert tasks[1].phase == tasks[2].phase == Phase.BUILT
    assert engine._integration_lane_step() == ["b", "c"]
    assert integrated == ["a", "b", "c"]


def test_enqueue_orders_by_dispatch_seq(project):
    """The lane queue is kept in ascending dispatch order whatever the enqueue
    order, and enqueueing a key already queued leaves it in place."""
    tasks = [StoryTask(story_key=f"s{seq}", epic=1, dispatch_seq=seq) for seq in (3, 1, 2)]
    engine, _ = _lane_seam(project, tasks, [])
    for _ in range(2):
        for task in tasks:
            engine._enqueue_for_integration(task)
    assert engine.state.integration_queue == ["s1", "s2", "s3"]


def test_run_end_pauses_on_a_built_unit_left_behind_an_unfinished_head(project):
    """A clean finish never stamps a run finished over a BUILT unit it could not
    integrate: run-end GC would skip it silently. The run pauses naming it, for
    `resume` to integrate.

    Ablation: delete the raise in `_require_integration_drained` and this FAILS.
    """
    from bmad_loop.engine import RunPaused

    a = StoryTask(story_key="a", epic=1, phase=Phase.DEV_VERIFY, dispatch_seq=1)
    b = StoryTask(story_key="b", epic=1, phase=Phase.BUILT, dispatch_seq=2, worktree_path="unused")
    engine, integrated = _lane_seam(project, [a, b], ["a", "b"])

    with pytest.raises(RunPaused) as raised:
        engine._require_integration_drained()

    assert raised.value.stage == PAUSE_ESCALATION
    assert raised.value.story_key == "b"
    assert "built but not integrated" in raised.value.reason
    assert integrated == []
    assert load_state(engine.run_dir).integration_queue == ["a", "b"]


def test_run_end_integrates_a_built_unit_missing_from_the_queue(project):
    """The run-end drain re-queues every BUILT unit before stepping the lane, so a
    unit missing from the queue still integrates rather than being skipped by GC."""
    b = StoryTask(story_key="b", epic=1, phase=Phase.BUILT, dispatch_seq=2, worktree_path="unused")
    engine, integrated = _lane_seam(project, [b], [])

    engine._require_integration_drained()

    assert integrated == ["b"]
    assert b.phase == Phase.DONE
    assert engine.state.integration_queue == []
    assert engine.state.integration_cursor == 2


def test_unmerged_terminal_unit_with_a_removed_worktree_escalates_on_resume(project):
    """DW-385's re-merge needs the unit mounted: `merge_local` checks the unit HEAD
    still equals `commit_sha` before merging it. A worktree removed by hand in the
    BUILT-before-merge window cannot be checked, so the resume escalates naming it —
    never merges unverified bytes, never carries onto a target the unit did not
    reach, and leaves the branch holding the commit for the operator.
    """
    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [wt_dev_effect(project, "1-1-a", followup_review=False)])
    crash_at_merge_back(engine, after="commit")
    assert engine.run().crashed
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    git(project.project, "worktree", "remove", "--force", crashed.worktree_path)

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.paused and summary.escalated == 1 and summary.done == 0
    assert "gone or unopenable" in summary.paused_reason
    task = load_state(resumed.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED and not task.isolated_ledger_carried
    assert not verify.is_ancestor(project.project, crashed.commit_sha, "main")
    assert git(project.project, "rev-parse", crashed.branch).strip() == crashed.commit_sha
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"
    kinds = journal_kinds(resumed)
    assert "unit-merge-started" not in kinds and "resume-ledger-carry" not in kinds


def test_terminal_unit_without_a_commit_does_not_replay_a_board_advance(project):
    """Merge evidence still gates the replay now that nearly every story has a
    payload.

    Before #350 a DONE story with no ledger write fell out of the eligibility
    disjunct and never reached the merge-evidence check at all; the board record
    puts it there on the ordinary path, so the guard that used to be shadowed is now
    the only thing standing between a terminal phase and a carry onto a branch that
    never landed. With no recorded `commit_sha` there is nothing to re-merge
    (DW-385 merges only a recorded commit), so the replay skips. A tracked board
    makes the refusal legible: the carry would advance it, so `ready-for-dev` is
    proof the body did not run.
    """
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [])
    engine.state.target_branch = "main"
    worktree = engine.run_dir / "worktrees" / "1-1-a"
    worktree.mkdir(parents=True)
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.DONE,
        worktree_path=str(worktree),
        branch="bmad-loop/test-run/1-1-a",
        board_advance_intended="done",
    )
    engine.state.tasks[task.story_key] = task

    engine._replay_unlatched_ledger_carries()

    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "ready-for-dev"
    assert task.isolated_ledger_carried is False
    assert task.phase == Phase.DONE
    kinds = journal_kinds(engine)
    assert "resume-ledger-carry" not in kinds and "unit-merge-started" not in kinds
    assert _board_carry_events(engine) == []


def test_a_park_confirms_only_after_its_board_advance_is_carried(project):
    """`confirm` reads the COMMITTED board, so the crash window is visible to it.

    In the merge-to-carry window the park record and its spec have landed on the
    target while the main board still says `ready-for-dev`, and `confirm` refuses
    on exactly that disagreement rather than flipping a board on the record's word.
    The replay is what makes the story confirmable — this is the operator-facing
    consequence of stranding the carry, and it lives here rather than in
    test_operatoractions.py because only the engine can reach the window.
    """
    from bmad_loop import operatoractions

    ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(
                project,
                "1-1-a",
                final_status="awaiting-operator",
                followup_review=False,
                operator_actions=["publish the DNS record"],
            )
        ],
    )
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed

    (parked,) = operatoractions.resolve(project.project, project)
    assert parked.spec_status == "awaiting-operator"  # the spec rode the merge
    assert parked.board_status == "ready-for-dev"  # the board did not
    assert not parked.confirmable
    assert parked.committed_drift() == "the board now says ready-for-dev"

    resumed, _ = resume_engine(project, engine)
    assert resumed.run().awaiting_operator == 1

    (parked,) = operatoractions.resolve(project.project, project)
    assert parked.board_status == "awaiting-operator"
    assert parked.committed_drift() is None
    assert parked.confirmable


def test_a_gitignored_board_story_finished_by_one_run_is_not_re_picked_by_the_next(project):
    """#350 end to end, across the run boundary that is the only place it shows.

    Both halves have to hold for this to pass, and neither can stand in for the
    other. WITHOUT THE SEED run 1 does not finish at all: the worktree has no board,
    `verify_dev` reads that missing file through `story_status`, and
    `SprintStatusError` takes the run down. WITHOUT THE CARRY run 1 finishes
    perfectly and the damage is invisible until run 2 — inside a single run
    `state.tasks` shields a finished story from `_pick_next` no matter what the board
    says, so a fresh RunState reading the MAIN board is the only thing that can tell
    a carried advance from a lost one.

    That makes run 2 the discriminating assertion of the whole bundle: it is
    `_pick_next`'s own reader, against `ACTIONABLE_STATUSES`, over the file the
    orchestrator actually kept. A lost advance leaves `ready-for-dev` there, and the
    next unattended run hands finished work back to a dev session.

    The board's FULL text is asserted, not just the story's status: the carry runs
    through `_set_mapping_value`, so this doubles as #366's oracle at the top layer —
    one value moved, `last_updated`'s unquoted `01-06-2026 10:00` (spaces and all)
    untouched, no line fabricated. A `yaml.safe_load` comparison would see none of
    that.
    """
    rel = ignored_sprint(project, {"1-1-a": "ready-for-dev"})
    parked_board = project.sprint_status.read_text()
    first_engine, first_adapter = make_engine(
        project, [wt_dev_effect(project, "1-1-a", followup_review=False)]
    )

    first = first_engine.run()

    # run 1: the seed's half — it completes rather than crashing on the missing board
    assert first_engine.state.crash_error is None and not first.crashed
    assert first.done == 1 and not first.paused
    assert first_engine.state.tasks["1-1-a"].phase == Phase.DONE
    assert len(first_adapter.sessions) == 1
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    # run 1: the carry's half — the main board moved, and ONLY where it should have
    assert project.sprint_status.read_text() == parked_board.replace(
        "1-1-a: ready-for-dev", "1-1-a: done"
    )
    assert not verify.path_tracked(project.project, rel)  # still git's to refuse
    assert worktree_clean(project.project)

    # Run 2 is a fresh RunState over the same project: nothing shields the story now
    # except the board itself.
    second_engine, second_adapter = make_engine(project, [], run_id="test-run-2")

    second = second_engine.run()

    assert second_adapter.sessions == []  # never re-picked, so never re-driven
    assert second.done == 0 and not second.crashed and not second.paused
    assert second_engine.state.tasks == {}
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]
    assert project.sprint_status.read_text() == parked_board.replace(
        "1-1-a: ready-for-dev", "1-1-a: done"
    )


def test_crashed_post_merge_story_close_replays_from_its_record(project):
    """A story whose ONLY ledger write is a declared close has every other carry
    payload empty, so the resume pass has to name this one to reach it."""
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])],
    )
    crash_at_merge_back(engine, after="merge")

    assert engine.run().crashed

    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.DONE and not crashed.isolated_ledger_carried
    # only the new disjunct can reach the carry
    assert crashed.story_closes_intended == ["DW-1"]
    assert not crashed.harvested_deferrals
    assert _ledger_entry(project, "DW-1").open

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    assert adapter.sessions == []
    assert "resume-ledger-carry" in journal_kinds(resumed)
    entry = _ledger_entry(project, "DW-1")
    assert entry.status.startswith("done") and not entry.open
    assert load_state(resumed.run_dir).tasks["1-1-a"].isolated_ledger_carried


def test_a_re_armed_story_does_not_carry_a_withdrawn_declaration(project, monkeypatch):
    """The record is re-derived at every commit boundary, and that is the whole of
    its staleness guard.

    `_close_declared_deferred` reads `closes_deferred:` LIVE and reassigns
    `story_closes_intended` before its own early return, so it needs no
    `_dev_phase` clear: DONE is reachable only
    through `_finalize_commit_phase`, which always re-enters the producer. A human
    who resolves an escalation by WITHDRAWING the declaration must not have the
    abandoned attempt's ids closed on their behalf — the exact stale-snapshot case
    `_declared_deferred_ids` reads live to avoid.
    """
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])],
    )
    real_finalize = verify.finalize_commit

    def commit_fails(*_a, **_k):
        raise verify.GitError("simulated commit failure")

    monkeypatch.setattr(verify, "finalize_commit", commit_fails)

    assert engine.run().paused

    escalated = load_state(engine.run_dir).tasks["1-1-a"]
    assert escalated.phase == Phase.ESCALATED
    assert escalated.story_closes_intended == ["DW-1"]  # recorded, and now stale
    # `_restore_deferred_closes` put the worktree ledger back; main never had it
    assert _ledger_entry(project, "DW-1").open

    monkeypatch.setattr(verify, "finalize_commit", real_finalize)
    assert (
        runs.rearm_escalation(
            engine.run_dir, "1-1-a", isolated_redrive=True, resolution_recorded=True
        ).story_key
        == "1-1-a"
    )

    resumed, _ = resume_engine(
        project,
        engine,
        # the resolve outcome: the story no longer claims to close anything
        [wt_dev_effect(project, "1-1-a", followup_review=False)],
    )
    summary = resumed.run()

    assert summary.done == 1 and not summary.paused and not summary.crashed
    assert _ledger_entry(project, "DW-1").open  # the withdrawn id stays open
    assert not resumed.state.tasks["1-1-a"].story_closes_intended
    carried = [e for e in resumed.journal.entries() if e["kind"] == "story-deferred-close-carried"]
    assert [e["dw_ids"] for e in carried] == []


def test_a_replayed_commit_still_records_the_story_close(project, monkeypatch):
    """Record the DECLARED ids, never the ones `mark_done_many` actually flipped.

    A host loss after `_close_declared_deferred` wrote the close but before the
    DONE save leaves the phase at the COMMITTING that was already persisted, and
    the resume arm re-enters `_finalize_commit_phase` — which re-runs the producer
    against a worktree ledger that ALREADY reads `done`. `classify` then reports
    every id `already_done` and `marked` is EMPTY. A record derived from `marked`
    is therefore never made on that replay, the carry finds an empty payload, and
    `close_unit_workspace` deletes the only copy — the exact defect `e88776a`
    fixed for the damped follow-up, arriving through a different door.

    Non-unwinding is the whole point: `_restore_deferred_closes` is neutralised
    (a SIGKILL runs no except arm) so the close survives on disk, and the durable
    state.json is put back over whatever `run()`'s unwind-`finally` wrote.
    """
    ignore_before_commit(project, "deferred-work.md")
    write_ledger(project, {"DW-1": "open"})
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a", followup_review=False, closes_deferred=["DW-1"])],
    )
    snap: dict = {}

    def host_loss(*_a, **_k):
        # nothing has saved since the COMMITTING advance, so these bytes ARE the
        # durable state at the instant of the kill — the record is memory-only
        snap["state"] = (engine.run_dir / "state.json").read_bytes()
        raise RuntimeError("host died after the declared close, before the DONE save")

    monkeypatch.setattr(verify, "finalize_commit", host_loss)
    monkeypatch.setattr(type(engine), "_restore_deferred_closes", lambda self, task, s: None)

    assert engine.run().crashed

    monkeypatch.undo()  # the host is back: the resume commits and unwinds normally

    worktree = Path(engine.state.tasks["1-1-a"].worktree_path)
    # the close exists, but only inside the unit worktree's gitignored ledger
    assert not _ledger_entry(project.rebased(worktree), "DW-1").open
    assert _ledger_entry(project, "DW-1").open

    (engine.run_dir / "state.json").write_bytes(snap["state"])
    durable = load_state(engine.run_dir).tasks["1-1-a"]
    assert durable.phase == Phase.COMMITTING
    assert not durable.story_closes_intended  # never reached disk — the replay re-derives it

    resumed, _ = resume_engine(project, engine)
    summary = resumed.run()

    assert summary.done == 1 and not summary.crashed and not summary.paused
    # the replay's own close flipped nothing (already done in the worktree) and the
    # carry still delivered, because the record is the declaration, not the receipt
    assert not worktree.is_dir()
    entry = _ledger_entry(project, "DW-1")
    assert entry.status.startswith("done") and not entry.open
    assert "resolution: resolved by story 1-1-a" in entry.body


# ------------------------------------------- remount reclaim: orphan preservation


def _open_args(project, key="1-1-a", branch_per="story"):
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    return (project.project, project, "test-run", key, "main", branch_per, run_dir)


def _dirty_refs(project) -> list[str]:
    out = git(
        project.project, "for-each-ref", "--format=%(refname)", "refs/attempt-preserve-dirty/"
    )
    return out.splitlines()


def _commit_project(project, message: str) -> str:
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", message)
    return rev_parse_head(project.project)


def test_remount_parks_dirty_orphan_before_reclaim(project):
    """An orphan the isolation flip left standing is force-removed by the remount's
    reclaim; its UNCOMMITTED state — a tracked edit and a run-created untracked file
    — is parked under ``refs/attempt-preserve-dirty/<run>-<head>-orphan`` first and
    the callback names the ref. A second orphaning of the same HEAD probes to
    ``-r2`` rather than overwriting the first snapshot.

    Ablation: drop the ``_preserve_orphan_state`` call and the remount still
    succeeds but ``preserved == []`` and no ref holds either file.
    """
    from bmad_loop.workspace import open_unit_workspace

    (project.project / "tracked.txt").write_text("v1\n")
    first, _ = _open_unit(project)  # commits tracked.txt with the sprint board
    (first.path / "tracked.txt").write_text("edited in the orphan\n")
    (first.path / "created.txt").write_text("run-created\n")
    orphan_head = rev_parse_head(first.path)

    preserved: list[tuple[str, str]] = []
    second = open_unit_workspace(
        *_open_args(project), on_orphan_preserved=lambda p, r: preserved.append((p, r))
    )

    assert second.path == first.path and second.path.is_dir()
    assert (second.path / "tracked.txt").read_text() == "v1\n"  # a fresh checkout
    assert not (second.path / "created.txt").exists()
    ref = f"refs/attempt-preserve-dirty/test-run-{orphan_head[:8]}-orphan"
    assert preserved == [(str(first.path), ref)]
    assert verify.ref_exists(project.project, ref)
    assert git(project.project, "show", f"{ref}:tracked.txt") == "edited in the orphan"
    assert git(project.project, "show", f"{ref}:created.txt") == "run-created"
    assert git(project.project, "rev-parse", f"{ref}^") == orphan_head  # parented at HEAD
    # the family scm.preserve_keep bounds — one ref, keep=1, nothing over budget
    assert verify.prune_preserve_dirty_refs(project.project, 1) == []

    (second.path / "created.txt").write_text("second orphaning\n")
    preserved.clear()
    open_unit_workspace(
        *_open_args(project), on_orphan_preserved=lambda p, r: preserved.append((p, r))
    )
    assert preserved == [(str(first.path), f"{ref}-r2")]
    assert git(project.project, "show", f"{ref}:created.txt") == "run-created"  # untouched
    assert git(project.project, "show", f"{ref}-r2:created.txt") == "second orphaning"
    assert len(_dirty_refs(project)) == 2  # both in the family preserve_keep bounds


def test_remount_over_clean_orphan_parks_nothing(project):
    """A clean orphan (tree == HEAD) is reclaimed silently: no ref, no callback."""
    from bmad_loop.workspace import open_unit_workspace

    first, _ = _open_unit(project)
    preserved: list[tuple[str, str]] = []
    second = open_unit_workspace(
        *_open_args(project), on_orphan_preserved=lambda p, r: preserved.append((p, r))
    )
    assert second.path == first.path and second.path.is_dir()
    assert preserved == []
    assert _dirty_refs(project) == []


SPEC_REL = "_bmad-output/implementation-artifacts/story-1-1-a.md"


def _ref_tree(project, ref: str) -> list[str]:
    return git(project.project, "ls-tree", "-r", "--name-only", ref).splitlines()


def _mount_ignored_artifacts(project, unit, *, ledger: str, board: str, spec: str) -> None:
    """Lay the three orchestrator-owned artifacts into a mount as IGNORED files —
    the state `WorktreeFlow` leaves behind when its ledger/board/accepted-spec seeds
    copy them in and the shield folds every seeded rel into the worktree-local
    `info/exclude`. Here the project's own committed `.gitignore` — checked out into
    the mount like any tracked file — is the shield; the predicate git answers is the
    same one, and `open_unit_workspace` is exercised directly, without provisioning."""
    mounted = project.rebased(unit.path)
    mounted.implementation_artifacts.mkdir(parents=True, exist_ok=True)
    mounted.deferred_work.write_text(ledger, encoding="utf-8")
    mounted.sprint_status.write_text(board, encoding="utf-8")
    (unit.path / SPEC_REL).write_text(spec, encoding="utf-8")


def test_remount_parks_the_orphans_owned_artifacts_over_a_clean_tree(project):
    """The orchestrator's OWN artifacts — deferred-work ledger, sprint board, bound
    spec — are ignored inside every mount by construction (seeded into a tracked-only
    checkout, then folded into the shield), so `untracked_files` never offers them as
    snapshot candidates and the reclaim's force-remove destroys the mount's only copy.

    The severity is the SILENCE: with a clean tracked tree the old snapshot returned
    ``None``, so there was no ref, no ``on_orphan_preserved`` callback and no journal
    line while the files went. This pins the clean-tree case specifically — nothing
    tracked is edited and there is not one non-ignored untracked file in the mount.

    Ablation: drop ``force_include`` from ``_preserve_orphan_state``'s
    ``snapshot_worktree`` call and the remount parks nothing — ``preserved == []``.
    """
    from bmad_loop.workspace import open_unit_workspace

    ignore_before_commit(project, "**/deferred-work.md", "**/sprint-status.yaml", "**/story-*.md")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    unit = open_unit_workspace(*_open_args(project), spec_file=SPEC_REL)
    _mount_ignored_artifacts(
        project,
        unit,
        ledger="# Deferred Work\n\n### DW-1: closed in the orphan\n\nstatus: done\n",
        board="development_status:\n  1-1-a: in-progress\n",
        spec="# story 1-1-a\n\nthe orphan's bound spec\n",
    )
    orphan_head = rev_parse_head(unit.path)
    # the tracked tree is CLEAN and nothing non-ignored is untracked: the whole
    # uncommitted delta is the three ignored artifacts
    assert git(unit.path, "status", "--porcelain") == ""
    assert verify.untracked_files(unit.path) == set()

    preserved: list[tuple[str, str]] = []
    second = open_unit_workspace(
        *_open_args(project),
        spec_file=SPEC_REL,
        on_orphan_preserved=lambda p, r: preserved.append((p, r)),
    )

    assert second.path == unit.path and second.path.is_dir()
    ref = f"refs/attempt-preserve-dirty/test-run-{orphan_head[:8]}-orphan"
    assert preserved == [(str(unit.path), ref)]
    assert "closed in the orphan" in git(
        project.project,
        "show",
        f"{ref}:{project.deferred_work.relative_to(project.project).as_posix()}",
    )
    assert "in-progress" in git(
        project.project,
        "show",
        f"{ref}:{project.sprint_status.relative_to(project.project).as_posix()}",
    )
    assert "bound spec" in git(project.project, "show", f"{ref}:{SPEC_REL}")
    # the reclaim did what it always did — the mount's copies are gone
    assert not project.rebased(second.path).deferred_work.exists()
    assert not (second.path / SPEC_REL).exists()


def test_remount_never_parks_an_orphans_unowned_ignored_files(project):
    """The forced include is NARROW on purpose. Parking every ignored path instead
    would push the seeded `_bmad/` tree, the adapters' MCP configs and venv residue
    into a ``refs/attempt-preserve-dirty/*`` object ``scm.preserve_keep`` retains 20
    deep — which is why that remedy was rejected. Only the three orchestrator-owned
    rels ride the snapshot; every other ignored file is reclaimed as before.

    Ablation A: widen ``_orphan_owned_rels`` to name every file under the mount.
    Ablation B: widen the staging instead — make ``snapshot_worktree``'s forced add
    ``git add -f -A``. Both park ``.venv/residue.txt`` and fail this test.
    """
    from bmad_loop.workspace import open_unit_workspace

    ignore_before_commit(
        project, "**/deferred-work.md", "**/sprint-status.yaml", "**/story-*.md", ".venv/", "*.log"
    )
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    unit = open_unit_workspace(*_open_args(project), spec_file=SPEC_REL)
    _mount_ignored_artifacts(
        project,
        unit,
        ledger="# Deferred Work\n\n### DW-1: item\n\nstatus: open\n",
        board="development_status:\n  1-1-a: in-progress\n",
        spec="# story 1-1-a\n",
    )
    (unit.path / ".venv").mkdir()
    (unit.path / ".venv" / "residue.txt").write_text("venv residue\n", encoding="utf-8")
    (unit.path / "session.log").write_text("stray ignored artifact\n", encoding="utf-8")
    orphan_head = rev_parse_head(unit.path)

    preserved: list[tuple[str, str]] = []
    open_unit_workspace(
        *_open_args(project),
        spec_file=SPEC_REL,
        on_orphan_preserved=lambda p, r: preserved.append((p, r)),
    )

    ref = f"refs/attempt-preserve-dirty/test-run-{orphan_head[:8]}-orphan"
    assert preserved == [(str(unit.path), ref)]
    assert ".venv/residue.txt" not in _ref_tree(project, ref)
    assert "session.log" not in _ref_tree(project, ref)
    # exhaustive, not just those two: HEAD's tracked tree plus exactly the three
    assert sorted(_ref_tree(project, ref)) == sorted(
        [
            *git(project.project, "ls-tree", "-r", "--name-only", "HEAD").splitlines(),
            project.deferred_work.relative_to(project.project).as_posix(),
            project.sprint_status.relative_to(project.project).as_posix(),
            SPEC_REL,
        ]
    )


def test_remount_parks_the_mounted_spec_when_the_artifacts_dir_is_out_of_tree(project):
    """An artifacts dir configured OUTSIDE the project tree is a supported shape, and
    `ProjectPaths.rebased` deliberately leaves it unmoved there — so the ledger and the
    board resolve outside the mount and must drop from the forced include: they are
    shared, not per-checkout, and the reclaim cannot destroy them.

    The spec must NOT drop with them. `_accepted_spec_seed` lays it inside the mount
    whatever the artifacts dir is doing, so there it is still the mount's only copy and
    the force-remove still takes it. Judging the candidates as a group is what made
    that leg inert: the ledger raises `ValueError` on `relative_to` first.

    Ablation: put the whole candidate loop back under one `try ... except (OSError,
    RuntimeError, ValueError): return ()` and the first candidate voids all three —
    nothing is forced in, the clean tracked tree parks nothing, `preserved == []`.
    """
    from bmad_loop.workspace import open_unit_workspace

    shared = project.project.parent / "shared-artifacts"
    shared.mkdir()
    paths = ProjectPaths(
        project=project.project,
        implementation_artifacts=shared,
        planning_artifacts=project.planning_artifacts,
    )
    # the two shared artifacts really exist, out of the repo entirely
    (shared / "deferred-work.md").write_text("# Deferred Work\n", encoding="utf-8")
    (shared / "sprint-status.yaml").write_text(
        "development_status:\n  1-1-a: ready-for-dev\n", encoding="utf-8"
    )
    ignore_before_commit(project, "**/story-*.md")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "ignore specs")

    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    open_args = (project.project, paths, "test-run", "1-1-a", "main", "story", run_dir)
    spec_rel = "specs/story-1-1-a.md"
    unit = open_unit_workspace(*open_args, spec_file=spec_rel)
    (unit.path / "specs").mkdir()
    (unit.path / spec_rel).write_text("# story 1-1-a\n\nthe mount's only copy\n", encoding="utf-8")
    orphan_head = rev_parse_head(unit.path)
    # the ledger and board rebase OUTSIDE the mount; the spec is inside it
    mounted = paths.rebased(unit.path)
    assert mounted.deferred_work == shared / "deferred-work.md"
    assert not mounted.deferred_work.is_relative_to(unit.path)
    # and the tracked tree is clean, so only the forced include can park anything
    assert git(unit.path, "status", "--porcelain") == ""
    assert verify.untracked_files(unit.path) == set()

    preserved: list[tuple[str, str]] = []
    open_unit_workspace(
        *open_args,
        spec_file=spec_rel,
        on_orphan_preserved=lambda p, r: preserved.append((p, r)),
    )

    ref = f"refs/attempt-preserve-dirty/test-run-{orphan_head[:8]}-orphan"
    assert preserved == [(str(unit.path), ref)]
    assert "the mount's only copy" in git(project.project, "show", f"{ref}:{spec_rel}")
    # the shared pair is not in the ref — and was never the reclaim's to destroy
    assert sorted(_ref_tree(project, ref)) == sorted(
        [*git(project.project, "ls-tree", "-r", "--name-only", "HEAD").splitlines(), spec_rel]
    )
    assert (shared / "deferred-work.md").read_text(encoding="utf-8") == "# Deferred Work\n"
    assert (shared / "sprint-status.yaml").is_file()


def test_remount_over_plain_directory_never_snapshots_the_project_tree(project):
    """The run dir lives INSIDE the project checkout, so a plain (non-worktree)
    directory at the mount path must not have git run in it: `status`/`add` there
    would address the PROJECT's own working tree and park the operator's edits as
    the orphan's. The guard is ``verify.worktree_is_registered``; a failing guard
    falls through to the reclaim exactly as before.

    Ablation: drop the ``worktree_is_registered`` half of the guard and the dirty
    project checkout is snapshotted — ``_dirty_refs`` is non-empty and holds
    ``operator.txt``.
    """
    from bmad_loop.workspace import open_unit_workspace

    (project.project / "tracked.txt").write_text("v1\n")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    run_dir = project.project / ".bmad-loop" / "runs" / "test-run"
    plain = run_dir / "worktrees" / "1-1-a"
    plain.mkdir(parents=True)
    (plain / "leftover.txt").write_text("rmtree residue\n")
    # the operator's own uncommitted work in the project checkout
    (project.project / "tracked.txt").write_text("operator edit\n")
    (project.project / "operator.txt").write_text("operator untracked\n")

    preserved: list[tuple[str, str]] = []
    unit = open_unit_workspace(
        *_open_args(project), on_orphan_preserved=lambda p, r: preserved.append((p, r))
    )

    assert unit.path == plain.resolve() and unit.path.is_dir()
    assert not (unit.path / "leftover.txt").exists()  # reclaimed as before
    assert preserved == []
    assert _dirty_refs(project) == []
    # the project tree was neither read as the orphan nor touched
    assert (project.project / "tracked.txt").read_text() == "operator edit\n"
    assert (project.project / "operator.txt").read_text() == "operator untracked\n"


def test_remount_refuses_when_orphan_snapshot_fails(project, monkeypatch):
    """A capture failure over a dirty orphan is a gate (#340): the remount raises
    ``GitError`` and the orphan is left standing, dirty files intact, for manual
    recovery — never force-removed past work that could not be parked.

    Ablation: swallow the ``snapshot_worktree`` failure in ``_preserve_orphan_state``
    (``except GitError: return``) and the remount succeeds over the orphan — no
    ``GitError``, ``created.txt`` gone.
    """
    from bmad_loop.workspace import open_unit_workspace

    first, _ = _open_unit(project)
    (first.path / "created.txt").write_text("run-created\n")

    def boom(*a, **k):
        raise verify.GitError("commit-tree: disk says no")

    monkeypatch.setattr(verify, "snapshot_worktree", boom)

    with pytest.raises(verify.GitError, match="left standing.*disk says no"):
        open_unit_workspace(*_open_args(project))

    assert first.path.is_dir()
    assert (first.path / "created.txt").read_text() == "run-created\n"
    assert verify.worktree_is_registered(project.project, first.path)
    assert _dirty_refs(project) == []


def test_engine_remount_journals_orphan_preservation(project):
    """Engine wiring: the orphan snapshot the open parks is journaled as
    ``isolation-flip-orphan-preserved`` with the worktree and ref, so an operator
    reading the run's journal can find the recovery ref next to the
    ``isolation-flip-orphaned-worktree`` record that named the orphan."""
    orphan, _ = _open_unit(project)
    (orphan.path / "created.txt").write_text("run-created\n")

    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    summary = engine.run()

    assert summary.done == 1
    entries = [
        e for e in engine.journal.entries() if e["kind"] == "isolation-flip-orphan-preserved"
    ]
    assert len(entries) == 1
    assert entries[0]["story_key"] == "1-1-a"
    assert entries[0]["worktree"] == str(orphan.path)
    assert entries[0]["ref"].startswith("refs/attempt-preserve-dirty/test-run-")
    assert git(project.project, "show", f"{entries[0]['ref']}:created.txt") == "run-created"


# ------------------------------------------- run-branch remount catches up to base


def test_run_branch_remount_fast_forwards_to_an_advanced_base(project):
    """branch_per=run: a run branch whose tip is an ancestor of the (advanced)
    pinned base is fast-forwarded to the base before the mount — the isolation-flip
    shape where a story landed in place on the target while the run branch was
    unmounted. The mount and the baseline come up at the base.

    Ablation: drop the ``reset_branch_if_tip`` fast-forward arm and the mount comes
    up at the stale run tip (``HEAD == old_tip``, not the advanced base).
    """
    from bmad_loop.workspace import discard_worktree, open_unit_workspace

    first, run_dir = _open_unit(project, branch_per="run")
    old_tip = rev_parse_head(first.path)
    discard_worktree(project.project, str(first.path), "", run_dir=run_dir)  # flip away
    (project.project / "landed-in-place.txt").write_text("story committed on main\n")
    advanced = _commit_project(project, "story landed in place")
    assert advanced != old_tip

    second = open_unit_workspace(*_open_args(project, branch_per="run"))

    assert rev_parse_head(second.path) == advanced
    assert git(project.project, "rev-parse", f"refs/heads/{second.branch}") == advanced
    assert second.baseline == advanced
    assert (second.path / "landed-in-place.txt").exists()


def test_run_branch_remount_merges_a_diverged_base(project):
    """branch_per=run, diverged: the run branch carries a unit the target lacks
    AND the target advanced without the run tip. The remount mounts at the tip and
    merges the base into the run branch inside the fresh mount; HEAD is a merge
    commit whose parents are exactly the run tip and the base, and the returned
    baseline is that merge commit (the tree the session starts from).

    Ablation: drop the ``catch_up_base`` merge and HEAD stays at the run tip with
    a single parent and no ``target.txt``.
    """
    from bmad_loop.workspace import discard_worktree, open_unit_workspace

    first, run_dir = _open_unit(project, branch_per="run")
    (first.path / "unit.txt").write_text("landed on the run branch\n")
    git(first.path, "add", "-A")
    git(first.path, "commit", "-q", "-m", "unit on run branch")
    run_tip = rev_parse_head(first.path)
    discard_worktree(project.project, str(first.path), "", run_dir=run_dir)
    (project.project / "target.txt").write_text("advanced without the run tip\n")
    base = _commit_project(project, "target advances")

    second = open_unit_workspace(*_open_args(project, branch_per="run"))

    head = rev_parse_head(second.path)
    parents = git(second.path, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert set(parents) == {run_tip, base}
    assert second.baseline == head
    assert git(project.project, "rev-parse", f"refs/heads/{second.branch}") == head
    assert (second.path / "unit.txt").exists() and (second.path / "target.txt").exists()
    assert worktree_clean(second.path)


def test_run_branch_remount_refuses_a_conflicting_base(project):
    """branch_per=run, diverged with a content conflict: the catch-up merge is
    aborted, the just-created mount is dropped, the run branch tip is unchanged,
    and ``GitError`` names the refusal — an operator must reconcile.

    Ablation: swallow the merge failure (``except GitError: pass`` around the
    catch-up) and the open returns a mounted worktree — no ``GitError``.
    """
    from bmad_loop.workspace import discard_worktree, open_unit_workspace

    (project.project / "conflict.txt").write_text("base\n")
    first, run_dir = _open_unit(project, branch_per="run")
    (first.path / "conflict.txt").write_text("run branch\n")
    git(first.path, "commit", "-q", "-am", "run side")
    run_tip = rev_parse_head(first.path)
    discard_worktree(project.project, str(first.path), "", run_dir=run_dir)
    (project.project / "conflict.txt").write_text("target\n")
    _commit_project(project, "target side")

    with pytest.raises(verify.GitError, match="diverged from main"):
        open_unit_workspace(*_open_args(project, branch_per="run"))

    assert not first.path.exists()
    assert first.path not in [p.resolve() for p in worktree_list(project.project)]
    assert git(project.project, "rev-parse", f"refs/heads/{first.branch}") == run_tip


def test_run_branch_remount_after_squash_integration_merges_clean(project):
    """The diverged arm is the NORMAL serial-unit shape under
    ``merge_strategy = "squash"``: the target receives a squash commit that does not
    contain the run tip. Identical content on both sides merges clean, so the next
    unit mounts on a merge commit holding both histories with no conflict."""
    from bmad_loop.workspace import discard_worktree, open_unit_workspace

    first, run_dir = _open_unit(project, branch_per="run")
    (first.path / "unit.txt").write_text("landed on the run branch\n")
    git(first.path, "add", "-A")
    git(first.path, "commit", "-q", "-m", "unit on run branch")
    run_tip = rev_parse_head(first.path)
    discard_worktree(project.project, str(first.path), "", run_dir=run_dir)
    git(project.project, "merge", "--squash", "-q", run_tip)
    squashed = _commit_project(project, "squash of the unit")

    second = open_unit_workspace(*_open_args(project, branch_per="run"))

    parents = git(second.path, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert set(parents) == {run_tip, squashed}
    assert worktree_clean(second.path)
    assert git(second.path, "diff", "--stat", squashed, "HEAD") == ""  # same tree


@pytest.mark.parametrize("strategy", ["ff", "merge", "squash"])
def test_run_branch_serial_units_stay_green_under_every_strategy(project, strategy):
    """Regression fence for the catch-up: two serial units under ``branch_per=run``
    integrate under all three strategies and main ends with both changes."""
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a"),
            wt_review_effect(project, "1-1-a", clean=True),
            wt_dev_effect(project, "1-2-b"),
            wt_review_effect(project, "1-2-b", clean=True),
        ],
        policy=wt_policy(branch_per="run", merge_strategy=strategy),
    )
    summary = engine.run()

    assert summary.done == 2 and not summary.paused and not summary.crashed
    src = (project.project / "src.txt").read_text()
    assert "change for 1-1-a" in src and "change for 1-2-b" in src
    assert "worktree-open-failed" not in journal_kinds(engine)


# --------------------------------------- remount refuses a branch held elsewhere


def test_story_remount_refuses_a_branch_checked_out_at_a_foreign_path(project, tmp_path):
    """`reset_branch_if_tip` is ``update-ref`` — a ref compare-and-swap that does not
    care which worktree has the branch checked out. When the story branch is held
    by a worktree OTHER than this unit's deterministic mount path (here: the
    operator ``git worktree move``d the retained recovery mount), the reset would
    move the ref under that checkout — its files and index still at the old tip —
    and the following ``worktree_add`` would fail on the held branch anyway. The
    remount refuses BEFORE any mutation: ``GitError`` names the branch and the
    foreign path, the branch tip is unchanged, the foreign checkout's HEAD still
    equals it, no preserve ref was written, and nothing was mounted at ``wt``.

    The branch held only by the orphan AT the mount path keeps remounting fine —
    `test_open_unit_workspace_reclaims_the_orphan_holding_its_mount_path` and
    `test_story_remount_preserves_named_tip_and_restarts_from_pinned_base` grade
    that arm.

    Ablation: drop the `_refuse_foreign_checkout` call in `open_unit_workspace` and
    this reddens — `GitError` still arrives (from ``worktree add``), but the branch
    ref has already been reset to the pinned base and the preserve ref written.
    """
    from bmad_loop.workspace import open_unit_workspace

    first, _run_dir = _open_unit(project, branch_per="story")
    (first.path / "attempt.txt").write_text("committed on the attempt\n")
    git(first.path, "add", "-A")
    git(first.path, "commit", "-q", "-m", "story attempt")
    tip = rev_parse_head(first.path)
    foreign = tmp_path / "moved-recovery-mount"
    git(project.project, "worktree", "move", str(first.path), str(foreign))
    assert not first.path.exists()
    (project.project / "advanced.txt").write_text("new base\n")
    pinned = _commit_project(project, "base advances")

    with pytest.raises(verify.GitError, match=rf"{first.branch}.*checked out at .*moved-recovery"):
        open_unit_workspace(*_open_args(project, branch_per="story"))

    assert git(project.project, "rev-parse", f"refs/heads/{first.branch}") == tip
    assert rev_parse_head(foreign) == tip
    assert tip != pinned
    assert git(project.project, "for-each-ref", "refs/attempt-preserve/") == ""
    assert not first.path.exists()
    assert first.path not in [p.resolve() for p in worktree_list(project.project)]


@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_story_remount_refuses_value_error_family_from_checkout_holder_resolution(
    project, tmp_path, monkeypatch, resolve_fault
):
    """Checkout identity uncertainty refuses before preserving or moving the branch."""
    from bmad_loop.workspace import open_unit_workspace

    first, _run_dir = _open_unit(project, branch_per="story")
    (first.path / "attempt.txt").write_text("committed on the attempt\n")
    git(first.path, "add", "-A")
    git(first.path, "commit", "-q", "-m", "story attempt")
    tip = rev_parse_head(first.path)
    holder = tmp_path / "unresolvable-holder"
    monkeypatch.setattr(verify, "branch_checkout_path", lambda _repo, _branch: holder)
    refuse_to_resolve(monkeypatch, holder, error=resolve_fault)

    with pytest.raises(verify.GitError) as excinfo:
        open_unit_workspace(*_open_args(project, branch_per="story"))

    assert isinstance(excinfo.value.__cause__, type(resolve_fault))
    assert excinfo.value.__cause__.args == resolve_fault.args
    assert git(project.project, "rev-parse", f"refs/heads/{first.branch}") == tip
    assert rev_parse_head(first.path) == tip
    assert git(project.project, "for-each-ref", "refs/attempt-preserve/") == ""


def test_run_branch_remount_refuses_a_fast_forward_under_a_foreign_checkout(project, tmp_path):
    """Same hazard on the `branch_per=run` arm: the fast-forward would fire (run tip
    is an ancestor of the advanced base) but the run branch is checked out at a
    path other than this unit's mount. The single occupancy check refuses before
    the ref move: the run branch stays at its tip, the foreign checkout's HEAD
    still equals it, and nothing was mounted.

    Ablation: drop the `_refuse_foreign_checkout` call and the run branch is
    fast-forwarded to the advanced base before ``worktree add`` refuses — the
    ``rev-parse`` assertion reddens.
    """
    from bmad_loop.workspace import open_unit_workspace

    first, _run_dir = _open_unit(project, branch_per="run")
    old_tip = rev_parse_head(first.path)
    foreign = tmp_path / "moved-recovery-mount"
    git(project.project, "worktree", "move", str(first.path), str(foreign))
    (project.project / "landed-in-place.txt").write_text("story committed on main\n")
    advanced = _commit_project(project, "story landed in place")
    assert advanced != old_tip

    with pytest.raises(verify.GitError, match=rf"{first.branch}.*checked out at .*moved-recovery"):
        open_unit_workspace(*_open_args(project, branch_per="run"))

    assert git(project.project, "rev-parse", f"refs/heads/{first.branch}") == old_tip
    assert rev_parse_head(foreign) == old_tip
    assert not first.path.exists()
    assert first.path not in [p.resolve() for p in worktree_list(project.project)]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="win32 strips trailing spaces at the API layer, so the shape cannot be registered",
)
def test_branch_checkout_path_keeps_a_foreign_checkouts_trailing_space(project):
    """The occupancy guard exempts the unit's OWN mount, so the reader must not hand it
    a foreign path that has been trimmed INTO that spelling.

    `branch_checkout_path` read `for-each-ref --format=%(worktreepath)` through
    `_git_out`, which returns `stdout.strip()`. A worktree registered at the unit's
    deterministic mount path PLUS a trailing space came back as the bare mount path,
    compared EQUAL to `wt` in `_refuse_foreign_checkout`, and was exempted as if it were
    this unit's own orphan. The ref then moved under a live foreign checkout — files and
    index left at the old tip — its tree went spuriously dirty, and `worktree add` failed
    on the held branch anyway: precisely the harm the guard was added to prevent, WITH the
    guard present. The function's own docstring already promised the opposite ("git's
    registered spelling, un-canonicalized"), so this is the promise being kept.

    The error could only ever go that unsafe way. `safe_segment` rstrips `". "` from every
    segment we compose, so our own mount path can never end in whitespace and a spurious
    REFUSE is unreachable; the negative control below pins that half.

    The shape is produced the same way the two sibling rows above produce a foreign
    checkout — a deliberate operator `git worktree move` — with a destination one space
    longer than the mount. git registers and reports that spelling verbatim.

    Three claims, because the first two alone cannot show the harm: the returned spelling
    keeps its space, it is therefore NOT equal to the mount path, and the remount refuses
    BEFORE any mutation — the branch tip is unchanged and the foreign checkout still
    holds it. Pre-fix a `GitError` still arrived (from `worktree add`), which is why the
    `match=` names the guard's own sentence and the tip assertion stands behind it.

    Ablation: revert the read to `_git_out` and this reddens on the returned spelling,
    with the unchanged-tip assertion reddening behind it (the exempted branch is reset to
    the pinned base before `worktree add` refuses).
    """
    from bmad_loop.workspace import open_unit_workspace

    first, _run_dir = _open_unit(project, branch_per="story")
    (first.path / "attempt.txt").write_text("committed on the attempt\n")
    git(first.path, "add", "-A")
    git(first.path, "commit", "-q", "-m", "story attempt")
    tip = rev_parse_head(first.path)
    # the unit's own deterministic mount path plus ONE trailing space: the whole point is
    # that `.strip()` collapses this spelling onto the path the guard exempts
    foreign = Path(f"{first.path} ")
    git(project.project, "worktree", "move", str(first.path), str(foreign))
    assert foreign.is_dir() and not first.path.exists()
    (project.project / "advanced.txt").write_text("new base\n")
    pinned = _commit_project(project, "base advances")
    assert tip != pinned

    holder = verify.branch_checkout_path(project.project, first.branch)

    assert holder is not None
    assert str(holder) == f"{first.path} "  # git's registered spelling, verbatim
    assert holder != first.path  # ...so it is not mistaken for this unit's own mount

    with pytest.raises(verify.GitError, match="would move the branch under that checkout"):
        open_unit_workspace(*_open_args(project, branch_per="story"))

    assert git(project.project, "rev-parse", f"refs/heads/{first.branch}") == tip
    assert rev_parse_head(foreign) == tip


def test_branch_checkout_path_answers_an_ordinary_mount_path_exactly(project):
    """Negative control for the row above: the un-stripped read must not OVER-refuse.

    Only the single `\\n` that `for-each-ref` frames each record with is removed, never
    arbitrary whitespace — so an ordinary registered path (the overwhelming majority, and
    the only shape `safe_segment` can compose) still round-trips to exactly the mount path
    the guard compares against, and the unit's own checkout stays EXEMPT. A reader that
    trimmed too little would leave the framing newline on, make every path unequal to its
    own mount, and turn the guard into a refusal on every ordinary remount.

    `_refuse_foreign_checkout` is called directly rather than through a remount because
    the exemption is the claim: it returns None on the unit's own mount and raises
    otherwise, so the call itself is the assertion.

    Ablated TWICE, because "does not raise" passes for every reason:

    * Return `Path(out)` un-trimmed (keep the framing `\\n`) and the equality assertion
      reddens — the spelling gains a newline.
    * With that equality assertion ALSO removed, the same ablation still reddens, now on
      `_refuse_foreign_checkout` raising `GitError` over the unit's own mount. So the
      negative half is not vacuous: it fails when the function over-refuses.
    """
    from bmad_loop.workspace import _refuse_foreign_checkout

    first, _run_dir = _open_unit(project, branch_per="story")

    holder = verify.branch_checkout_path(project.project, first.branch)

    assert holder == first.path  # exact round-trip: no framing left on, nothing eaten

    # the exemption still holds — this raises if the guard over-refuses its own mount
    _refuse_foreign_checkout(project.project, first.branch, first.path)


# ------------------------------------------------- resolve --adopt-branch (DW-386)


def _wt_escalating_dev(project, story_key, *, spec=True, status="in-review", operator_actions=None):
    """A dev session that FINISHES the work inside the unit worktree (a committed
    change plus a spec at `in-review`) and then raises a CRITICAL escalation — the
    false-positive-on-finished-work shape `resolve --adopt-branch` exists for."""

    def effect(spec_arg):
        cwd = spec_arg.cwd
        wt = project.rebased(cwd)
        baseline = rev_parse_head(cwd)
        src = cwd / "src.txt"
        src.write_text(src.read_text() + f"change for {story_key}\n")
        git(cwd, "add", "src.txt")
        git(cwd, "commit", "-q", "-m", f"work for {story_key}")
        sp = wt.implementation_artifacts / f"spec-{story_key}.md"
        sp.parent.mkdir(parents=True, exist_ok=True)
        if spec:
            write_spec(sp, status, baseline, operator_actions=operator_actions)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "escalations": [
                    {"type": "gap", "severity": "CRITICAL", "detail": "reviewer unsure"}
                ],
            },
        )

    return effect


def _escalate_with_kept_branch(project, **dev):
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(project, [_wt_escalating_dev(project, "1-1-a", **dev)])
    engine.run()
    task = engine.state.tasks["1-1-a"]
    assert engine.state.paused_stage == PAUSE_ESCALATION
    assert task.phase == Phase.ESCALATED
    assert task.worktree_path and Path(task.worktree_path).is_dir() and task.branch
    return engine


def test_adopt_escalated_branch_commits_merges_and_finishes(project):
    """DW-386: adopting an escalated story's kept branch finishes it through the
    existing COMMITTING recovery arm — no session, the change merged into the main
    checkout, the spec and the MAIN board at `done`, and the run finished."""
    engine = _escalate_with_kept_branch(project)

    branch = runs.adopt_escalated_branch(engine.run_dir, "1-1-a")
    adopted = load_state(engine.run_dir).tasks["1-1-a"]
    assert branch == adopted.branch
    assert adopted.phase == Phase.COMMITTING and adopted.adopt_pending

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    assert not summary.crashed and not summary.paused
    saved = load_state(engine.run_dir)
    assert saved.finished
    task = saved.tasks["1-1-a"]
    assert task.phase == Phase.DONE and not task.adopt_pending
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    main_spec = project.implementation_artifacts / "spec-1-1-a.md"
    assert verify.status_of(verify.read_frontmatter(main_spec)) == "done"
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    kinds = journal_kinds(resumed)
    assert "escalation-adopted" in kinds
    assert "resume-adopt" in kinds and "unit-merged" in kinds
    assert "resume-restart" not in kinds


def test_adopt_with_a_vanished_spec_re_escalates(project):
    """The latch is spent and the task re-ESCALATED (COMMITTING→ESCALATED is legal)
    when the spec is gone from the reopened worktree — never committed half-adopted."""
    engine = _escalate_with_kept_branch(project)
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")
    task = load_state(engine.run_dir).tasks["1-1-a"]
    spec = verify.resolve_spec_path(task.spec_file or "", project.rebased(Path(task.worktree_path)))
    spec.unlink()

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    assert summary.paused
    saved = load_state(engine.run_dir)
    assert not saved.finished
    assert saved.paused_stage == PAUSE_ESCALATION and saved.paused_story_key == "1-1-a"
    task = saved.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED and not task.adopt_pending
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    kinds = journal_kinds(resumed)
    assert "resume-adopt" in kinds and "unit-merged" not in kinds


def _kept_spec(project, engine):
    task = load_state(engine.run_dir).tasks["1-1-a"]
    return verify.resolve_spec_path(task.spec_file or "", project.rebased(Path(task.worktree_path)))


def _assert_adoption_re_escalated(project, engine, resumed, summary):
    assert summary.paused and not summary.crashed
    saved = load_state(engine.run_dir)
    assert not saved.finished
    assert saved.paused_stage == PAUSE_ESCALATION and saved.paused_story_key == "1-1-a"
    task = saved.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED and not task.adopt_pending
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    kinds = journal_kinds(resumed)
    assert "resume-adopt" in kinds and "unit-merged" not in kinds


def test_adopt_of_a_spec_with_no_status_re_escalates(project):
    """A kept spec whose frontmatter carries no `status` cannot be set to the
    terminal stage, so the adoption re-escalates instead of committing it."""
    engine = _escalate_with_kept_branch(project)
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")
    _kept_spec(project, engine).write_text("---\ntitle: t\n---\n\nbody\n", encoding="utf-8")

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    _assert_adoption_re_escalated(project, engine, resumed, summary)


def test_adopt_whose_spec_write_faults_re_escalates(project, monkeypatch):
    """A spec the status write refuses (`FrontmatterWriteError`) re-escalates the
    story and pauses the run rather than crashing it."""
    from bmad_loop.frontmatter import FrontmatterWriteError

    engine = _escalate_with_kept_branch(project)
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")

    def refuse(*_a, **_k):
        raise FrontmatterWriteError("status line cannot be rewritten")

    monkeypatch.setattr(verify, "set_frontmatter_status", refuse)
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    _assert_adoption_re_escalated(project, engine, resumed, summary)


def test_adopt_of_a_kept_spec_already_parked_latches_its_actions(project):
    """The kept spec is already at `awaiting-operator` with declared actions, but
    the task never latched them (only the park path does). Adoption reads them off
    the spec and parks, instead of adopting to `done` and dropping the owed actions.

    Ablation: drop the operator-actions latch in `Engine._apply_adoption` and this
    reddens with the story DONE."""
    actions = ["rotate the staging key"]
    engine = _escalate_with_kept_branch(
        project, status="awaiting-operator", operator_actions=actions
    )
    assert load_state(engine.run_dir).tasks["1-1-a"].operator_actions == []
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")

    resumed, adapter = resume_engine(project, engine)
    resumed.run()

    assert adapter.sessions == []
    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.AWAITING_OPERATOR
    assert task.operator_actions == actions
    main_spec = project.implementation_artifacts / "spec-1-1-a.md"
    assert verify.status_of(verify.read_frontmatter(main_spec)) == "awaiting-operator"
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "awaiting-operator"


def test_adopt_of_a_kept_parked_spec_with_park_disabled_adopts_to_done(project):
    """With operator parking disabled, a kept spec at `awaiting-operator` is not a
    park the policy recognises: adoption must not latch its actions, and the story
    lands DONE with spec and board at `done`.

    Ablation: drop the `_operator_park_enabled()` check in `Engine._apply_adoption`
    and this reddens with the story parked."""
    engine = _escalate_with_kept_branch(
        project, status="awaiting-operator", operator_actions=["rotate the staging key"]
    )
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")

    resumed, adapter = resume_engine(
        project, engine, policy=replace(wt_policy(), operator=OperatorPolicy(enabled=False))
    )
    resumed.run()

    assert adapter.sessions == []
    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.DONE and task.operator_actions == []
    main_spec = project.implementation_artifacts / "spec-1-1-a.md"
    assert verify.status_of(verify.read_frontmatter(main_spec)) == "done"
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"


def test_adopt_of_a_task_with_operator_actions_parks_it(project):
    """A task that declared operator actions adopts to `awaiting-operator`, so
    `_finalize_commit_phase` parks it rather than marking it DONE."""
    engine = _escalate_with_kept_branch(project)
    state = load_state(engine.run_dir)
    state.tasks["1-1-a"].operator_actions = ["rotate the staging key"]
    save_state(engine.run_dir, state)
    runs.adopt_escalated_branch(engine.run_dir, "1-1-a")

    resumed, adapter = resume_engine(project, engine)
    resumed.run()

    assert adapter.sessions == []
    task = load_state(engine.run_dir).tasks["1-1-a"]
    assert task.phase == Phase.AWAITING_OPERATOR and not task.adopt_pending
    main_spec = project.implementation_artifacts / "spec-1-1-a.md"
    assert verify.status_of(verify.read_frontmatter(main_spec)) == "awaiting-operator"
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "awaiting-operator"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


# ------------------------------------------- nested repo_root (DW-379)


def test_worktree_nested_repo_root_runs_and_merges_back(project):
    """DW-379 end to end: the BMAD project nested at `<repo>/app`, `repo_root` the
    checkout, `isolation = "worktree"`. The unit mount mirrors the main checkout, and
    the session runs in the mount PROJECT `<mount>/app` (DW-484: as it runs in the
    project in place — the tree holding the hook config and skills provisioning
    seeded, which no coding CLI discovers from the mount root), where its workspace
    paths and the spec it writes also sit; the persisted spec spelling is
    project-relative; the unit merges back and leaves the main tree clean.

    Ablation: restore `project=new_root` in `ProjectPaths.rebased` and the workspace
    assertion reddens on `<mount>` — the session would look for its artifacts in the
    OUTER tree's `_bmad-output`. Restore `cwd=self.workspace.root` in
    `Engine._run_session`'s SessionSpec and the run crashes before `done`: the
    fake session, treating its cwd as the mount project, writes above the mount."""
    paths = nested_repo_root_paths(project)
    repo, app = paths.repo_root, paths.project
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    head_before = rev_parse_head(repo)
    seen: dict[str, object] = {}
    base = wt_dev_effect(paths, "1-1-a", followup_review=False)
    holder: dict[str, Engine] = {}

    def dev(spec):
        seen["cwd"] = spec.cwd.resolve()
        seen["project"] = holder["engine"].workspace.paths.project
        result = base(spec)
        seen["spec"] = Path(result.result_json["spec_file"])
        return result

    engine, adapter = make_engine(paths, [dev])
    # a real profile, so the module-skill copy and its delivery probe actually run
    attach_profile(adapter)
    engine.state.repo_root = str(repo)  # as runsetup stamps it at run start
    holder["engine"] = engine

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, journal_kinds(engine)
    cwd = seen["cwd"]
    assert isinstance(cwd, Path) and cwd.name == "app"
    mount = cwd.parent
    assert mount != repo.resolve() and mount.parent.name == "worktrees"
    assert seen["project"] == mount / "app" == cwd
    impl = mount / "app" / "_bmad-output" / "implementation-artifacts"
    assert seen["spec"] == impl / "spec-1-1-a.md"
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DONE
    assert rev_parse_head(repo) != head_before
    assert "change for 1-1-a" in (repo / "src.txt").read_text()
    # the spec merged back to the main project, not to the checkout root
    assert (app / "_bmad-output" / "implementation-artifacts" / "spec-1-1-a.md").is_file()
    assert not (repo / "_bmad-output" / "implementation-artifacts" / "spec-1-1-a.md").exists()
    assert sprintstatus.story_status(paths.sprint_status, "1-1-a") == "done"
    assert [p.resolve() for p in worktree_list(repo)] == [repo.resolve()]
    assert worktree_clean(repo, project=app)
    kinds = journal_kinds(engine)
    assert "unit-merged" in kinds
    assert "worktree-seed-dropped" not in kinds
    assert "worktree-module-skills-dropped" not in kinds


def test_nested_codex_hook_trust_is_queried_at_the_mount_project(project, monkeypatch):
    """DW-341 under DW-484's nested layout: provisioning writes `.codex/hooks.json`
    into the mount PROJECT `<mount>/app` and the session launches there, so both trust
    gates — unit entry in `run_isolated` and per session in `Engine._run_session` —
    query that path. The mount root holds no hook config; querying it would escalate
    every nested Codex unit as unreadable or untrusted before its first session.

    Ablation, performed: query `worktree` instead of `self._mount_project(worktree)` in
    `gate_codex_hook_trust` and both queries name the mount root."""
    from bmad_loop.adapters.profile import get_profile

    paths = nested_repo_root_paths(project)
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(paths, [wt_dev_effect(paths, "1-1-a", followup_review=False)])
    engine.state.repo_root = str(paths.repo_root)
    monkeypatch.setattr(adapter, "profile", get_profile("codex"), raising=False)
    queried: list[Path] = []

    def trust(path, _profile, *, binary=None, marker=None):
        queried.append(path)
        return worktree_flow.codex_trust.TrustResult("trusted", "stub")

    monkeypatch.setattr(worktree_flow.codex_trust, "project_hook_trust", trust)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, journal_kinds(engine)
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "")
    assert wt.parent.name == "worktrees"
    # unit entry (dev and review share the mock, so deduped), then the dev session
    assert queried == [wt / "app"] * 2


def _nested_unit(project):
    """Nested roots, a committed board, an engine, and one mounted unit."""
    from bmad_loop.workspace import open_unit_workspace

    paths = nested_repo_root_paths(project)
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(paths, [])
    engine.state.repo_root = str(paths.repo_root)
    unit = open_unit_workspace(
        paths.repo_root, paths, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    return paths, engine, unit


def test_nested_reopen_reanchors_on_the_mount_project(project):
    """`reopen_unit` re-absolutizes the persisted (project-relative) spellings onto the
    reopened mount's PROJECT, `<mount>/app` — never the mount root, where the same
    relative spelling names the outer tree.

    Ablation: re-anchor on `wt` in `reopen_unit` and both assertions land at
    `<mount>/_bmad-output/...`."""
    _paths, engine, unit = _nested_unit(project)
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_VERIFY)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/dispatched.md"

    reopened = engine._reopen_unit(task)

    assert reopened.workspace.paths.project == unit.path.resolve() / "app"
    assert task.spec_file == str(unit.path / "app" / "_bmad-output/accepted.md")
    assert task.dispatched_spec_file == str(unit.path / "app" / "_bmad-output/dispatched.md")


def test_nested_mount_writers_pin_the_mount_project_and_still_write(project):
    """DW-445 under nesting: the engine's mount writers pin ``<mount>/app`` — the
    ``confine_root`` they open, `RunState.mount_project`'s anchor — not the mount
    root, and a real repair reset through that pin lands in the mount's project.

    Ablation: pin ``workspace.root`` in `_mount_root_identity` (answer the mount
    root's identity) and the reset refuses with `UnconfinedWriteError` — this row
    guards the pinned root."""
    import os

    from bmad_loop import platform_util

    _paths, engine, unit = _nested_unit(project)
    engine.workspace = unit.workspace
    mount_project = unit.workspace.paths.project
    assert mount_project == unit.path.resolve() / "app"  # the premise (DW-379)
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_VERIFY)
    task.worktree_path = str(unit.path)
    task.worktree_identity = platform_util.root_identity_record(unit.path)  # the mint
    identity = engine._mount_root_identity(task, mount_project)
    assert identity is not None
    assert (identity.st_dev, identity.st_ino) == (
        os.lstat(mount_project).st_dev,
        os.lstat(mount_project).st_ino,
    )

    spec = mount_project / "_bmad-output" / "implementation-artifacts" / "spec-1-1-a.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(
        "---\nstatus: done\n---\n\nbody\n\n## Auto Run Result\n\nStatus: done\n",
        encoding="utf-8",
    )
    task.spec_file = str(spec)

    engine._reset_spec_for_repair(task)

    text = spec.read_text(encoding="utf-8")
    assert "status: in-progress" in text
    assert "## Auto Run Result" not in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_nested_mount_writers_refuse_a_worktree_swapped_for_a_link(project, tmp_path, monkeypatch):
    """DW-445 under nesting: the unit worktree ABOVE ``<mount>/app`` swapped for a
    link to an outside copy. A fresh `lstat` of ``<mount>/app`` follows the link to a
    real directory, so pinning the project alone would accept the outside tree; the
    chain pin refuses, the marker repair journals `spec-marker-repair-failed`, and
    the outside copy is unchanged. The unpinned control shows the same swap really
    appends the marker outside.

    Ablation: pin only the root in `runs.mount_root_identity` (skip the components
    from ``mount`` down) and the marker lands in the outside copy."""
    import os

    from bmad_loop import platform_util

    if not platform_util.DIR_FD_ANCHORED_WRITES:
        pytest.skip("dir-fd anchoring")
    _paths, engine, unit = _nested_unit(project)
    engine.workspace = unit.workspace
    mount_project = unit.workspace.paths.project
    spec = mount_project / "_bmad-output" / "implementation-artifacts" / "spec-1-1-a.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    original = "---\nstatus: done\n---\n\n## Intent\n\nbody\n"
    spec.write_text(original, encoding="utf-8")
    worktree = unit.workspace.root
    record = platform_util.root_identity_record(worktree)  # the mint, before the swap
    outside = tmp_path / "outside"
    shutil.copytree(worktree, outside, symlinks=True)
    worktree.rename(worktree.with_name(worktree.name + "-aside"))
    worktree.symlink_to(outside, target_is_directory=True)
    outside_spec = outside / spec.relative_to(worktree)
    assert os.path.isdir(mount_project)  # the premise: the spelling still reaches a dir
    task = StoryTask(
        "1-1-a", 1, spec_file=str(spec), worktree_path=str(worktree), worktree_identity=record
    )

    engine._repair_spec_marker(task, {"spec_file": str(spec), "status": "done"})

    (failed,) = [e for e in engine.journal.entries() if e["kind"] == "spec-marker-repair-failed"]
    # The spec is spelled under the mount project, so the write takes the CONFINED
    # arm, where a pin mismatch is `open_dir_confined`'s refusal of the opened root:
    # "cannot reach … without a redirect" (the "pinned to" wording is the external
    # arm's pre-check). Nothing below the root is a link, so only the pin can refuse
    # here — the unpinned control below walks the same path and writes.
    assert "UnconfinedWriteError" in failed["error"]
    assert "without a redirect" in failed["error"]
    assert outside_spec.read_text(encoding="utf-8") == original

    monkeypatch.setattr(Engine, "_mount_root_identity", lambda self, task, root: None)  # control
    engine._repair_spec_marker(task, {"spec_file": str(spec), "status": "done"})
    assert "## Auto Run Result" in outside_spec.read_text(encoding="utf-8")


def test_nested_finish_inflight_reanchors_on_the_mount_project(project, monkeypatch):
    """`_finish_inflight`'s pre-discard re-anchor uses the mount PROJECT too.

    Ablation: re-anchor on `Path(task.worktree_path)` in `_finish_inflight` and both
    assertions land at `<mount>/_bmad-output/...`."""
    _paths, engine, unit = _nested_unit(project)
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = "_bmad-output/accepted.md"
    task.dispatched_spec_file = "_bmad-output/dispatched.md"
    engine.state.tasks["1-1-a"] = task
    seen: dict[str, str | None] = {}

    class _StopAtDiscard(Exception):
        pass

    def _spy(*_args, **_kwargs):
        seen["spec_file"] = task.spec_file
        seen["dispatched_spec_file"] = task.dispatched_spec_file
        raise _StopAtDiscard

    monkeypatch.setattr("bmad_loop.engine.discard_worktree", _spy)

    with pytest.raises(_StopAtDiscard):
        engine._finish_inflight()

    assert seen["spec_file"] == str(unit.path / "app" / "_bmad-output/accepted.md")
    assert seen["dispatched_spec_file"] == str(unit.path / "app" / "_bmad-output/dispatched.md")


def test_nested_restart_release_keeps_the_project_relative_spelling(project):
    """`_discard_unit_for_restart` releases the mount's spec ownership relative to the
    mount PROJECT, so the durable spelling is the project-relative one a replacement
    mount (or the main checkout) re-resolves against its own project — not
    `app/_bmad-output/...`, which would then double the offset.

    Ablation: release without the mount project (`release_mount_owned_state()`) and
    this reddens on `app/_bmad-output/...`."""
    _paths, engine, unit = _nested_unit(project)
    rel = "_bmad-output/implementation-artifacts/spec-1-1-a.md"
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = str(unit.path / "app" / rel)
    task.dispatched_spec_file = str(unit.path / "app" / rel)
    engine.state.tasks["1-1-a"] = task

    engine._discard_unit_for_restart(task)

    assert task.worktree_path == ""
    assert task.spec_file == rel
    assert task.dispatched_spec_file is None


def test_nested_orphaned_mount_release_keeps_the_project_relative_spelling(project):
    """`_release_orphaned_mount` (a restart that will run in main after an isolation
    flip) releases relative to the mount PROJECT, for the reason the row above gives.

    Ablation: release without the mount project and this reddens on `app/...`."""
    _paths, engine, unit = _nested_unit(project)
    rel = "_bmad-output/implementation-artifacts/spec-1-1-a.md"
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_RUNNING)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch
    task.spec_file = str(unit.path / "app" / rel)
    engine.state.tasks["1-1-a"] = task

    engine._release_orphaned_mount(task)

    assert task.worktree_path == ""
    assert task.spec_file == rel


def test_nested_missing_upstream_skill_escalates_before_dispatch(project, tmp_path):
    """DW-379: the completeness gate reads the MOUNT PROJECT under nested roots. A dev
    primitive linked to a shared install outside the repo passes the main checkout's
    through-link resolution under `app/.claude/skills` but cannot be copied into
    `<mount>/app/...`, so the unit escalates before any session — rather than probing
    the checkout root, where no source exists and the gate would go inert (the #414
    silent stall).

    Ablation: make `base_skills_seed_incomplete` ignore `project=` and the run
    dispatches instead of escalating."""
    paths = nested_repo_root_paths(project)
    tree = ".claude/skills"
    ignore_before_commit(paths, ".claude/")
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    shared_skills = install_build_auto_skill(tmp_path / "shared", tree)
    linked_skill = paths.project / tree / DEV_PRIMITIVE_NEW
    linked_skill.parent.mkdir(parents=True)
    linked_skill.symlink_to(shared_skills / DEV_PRIMITIVE_NEW, target_is_directory=True)

    engine, adapter = make_engine(
        paths,
        [wt_dev_effect(paths, "1-1-a"), wt_review_effect(paths, "1-1-a", clean=True)],
    )
    attach_profile(adapter)
    engine.state.repo_root = str(paths.repo_root)

    summary = engine.run()

    assert summary.paused and adapter.sessions == []
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert f"{tree}/{DEV_PRIMITIVE_NEW}" in (engine.state.paused_reason or "")


def test_nested_missing_stories_support_probes_the_mount_project(project, tmp_path):
    """The stories-support probe `run_isolated` runs is handed the mount project
    (`_mount_roots(...)[1]`), `<mount>/app` under nested roots — where provisioning
    lands the skill tree. Probed at the checkout root it would find no tree at all.

    A direct probe, not a `run_isolated` drive: it grades the root `_mount_roots`
    hands the call site, and that the mount root is the wrong one to probe.

    Ablation: make `provision_roots` answer the checkout roots and the first assertion
    reddens. Green-ablation: swapping `run_isolated`'s call site back to `unit.path`
    does NOT redden this row — nothing here drives that call."""
    from bmad_loop.install import missing_stories_support

    paths = nested_repo_root_paths(project)
    tree = ".claude/skills"
    wt = tmp_path / "wt"
    install_build_auto_skill(wt / "app", tree, folder_id=True)
    flow = make_engine(paths, [])[0]._worktree_flow

    mount_project = flow._mount_roots(wt)[1]

    assert mount_project == wt / "app"
    assert missing_stories_support(mount_project, [tree]) == []
    assert missing_stories_support(wt, [tree]) != []


def test_nested_redrive_delivers_an_accepted_project_relative_spec(project):
    """A re-drive carrying an accepted, project-relative spec the checkout cannot
    deliver (gitignored under `app/`) into a replacement mount: the seed lands at the
    mount PROJECT, the delivery probe finds it there, and the unit dispatches with no
    escalation and no `accepted-spec-delivery-unreachable` record.

    Ablation: anchor the locator's destination (or the undelivered probe) on the mount
    root and the record fires / the session reads nothing."""
    paths = nested_repo_root_paths(project)
    rel = "_bmad-output/implementation-artifacts/accepted-ignored.md"
    ignore_before_commit(paths, rel)
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    (paths.project / rel).write_bytes(b"accepted operator bytes\n")

    engine, _ = make_engine(paths, [], policy=wt_policy(keep_failed=False))
    engine.state.repo_root = str(paths.repo_root)
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=rel)
    engine.state.tasks[task.story_key] = task
    seen: list[bytes] = []

    def drive(current):
        seen.append((engine.workspace.paths.project / rel).read_bytes())
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    assert seen == [b"accepted operator bytes\n"]
    assert task.phase != Phase.ESCALATED
    assert _undelivered_records(engine) == []
    assert "story-escalated" not in journal_kinds(engine)


def test_nested_stories_mode_unit_dispatches_with_its_primitive_under_the_project(project):
    """A stories-mode unit under nested roots, driven through `run_isolated`: the dev
    primitive lives at `app/.claude/skills`, provisioning lands it at `<mount>/app/...`,
    and the stories-support gate probes that mount project, so the unit dispatches
    with no escalation. The drive-level twin of
    `test_nested_missing_stories_support_probes_the_mount_project`, which grades the
    root but not the call site.

    Ablation: hand `missing_stories_support` `unit.path` in `run_isolated` and the
    gate finds no tree at the checkout root — the unit escalates before the drive."""
    paths = nested_repo_root_paths(project)
    tree = ".claude/skills"
    ignore_before_commit(paths, ".claude/")
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    install_build_auto_skill(paths.project, tree, folder_id=True)

    engine, adapter = make_engine(paths, [], policy=wt_policy(keep_failed=False))
    attach_profile(adapter)
    engine.state.repo_root = str(paths.repo_root)
    engine.state.target_branch = "main"
    engine.state.source = "stories"
    task = StoryTask("1-1-a", 1)
    engine.state.tasks[task.story_key] = task
    seen: list[Path] = []

    def drive(current):
        seen.append(engine.workspace.paths.project)
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, drive)

    assert len(seen) == 1 and seen[0].name == "app", journal_kinds(engine)
    assert task.phase != Phase.ESCALATED
    assert "story-escalated" not in journal_kinds(engine)


def test_nested_relocated_accepted_spec_is_found_at_the_mount_project(project):
    """A none-to-worktree re-drive under nested roots whose accepted spec is an
    ABSOLUTE path in the main project: it is relativized project-relative, seeded at
    `<mount>/app/<rel>`, and the relocated-spec delivery probe looks there — so the
    unit dispatches reading the accepted bytes instead of escalating with "accepted
    spec ... disappeared". The nested twin of
    `test_prior_dispatch_does_not_block_fresh_mounted_spec_binding`.

    Ablation: anchor `run_isolated`'s `accepted_probe` on `unit.path` and the probe
    checks `<mount>/<rel>`, finds nothing, and the unit escalates."""
    paths = nested_repo_root_paths(project)
    rel = "_bmad-output/implementation-artifacts/accepted-rearm.md"
    ignore_before_commit(paths, rel)
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    accepted = paths.project / rel
    accepted.parent.mkdir(parents=True, exist_ok=True)
    accepted.write_bytes(b"ignored accepted bytes\n")

    engine, _ = make_engine(paths, [], policy=wt_policy(keep_failed=False))
    engine.state.repo_root = str(paths.repo_root)
    engine.state.target_branch = "main"
    task = StoryTask("1-1-a", 1, spec_file=str(accepted))
    engine.state.tasks[task.story_key] = task
    observed: dict[str, object] = {}

    def bind_then_defer(current):
        engine._bind_dispatched_spec_for_attempt(current)
        observed["accepted"] = current.spec_file
        observed["bound"] = current.dispatched_spec_file
        observed["snapshot"] = current.dispatched_spec_snapshot
        observed["project"] = engine.workspace.paths.project
        current.phase = Phase.DEFERRED
        current.defer_reason = "test complete"

    engine._run_isolated(task, bind_then_defer)

    mount_project = observed.get("project")
    assert isinstance(mount_project, Path), journal_kinds(engine)
    assert mount_project.name == "app"
    assert observed["accepted"] == rel
    assert observed["bound"] == str(mount_project / rel)
    assert observed["snapshot"] == b"ignored accepted bytes\n"
    assert task.phase != Phase.ESCALATED
    assert "story-escalated" not in journal_kinds(engine)


# ---------------------------------------- workspace-trust seeding (DW-390)


def _trust_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "trust-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _attach_trust_profile(adapter):
    """The real claude profile plus a declared `[workspace_trust]` — the seam is
    per-profile, and claude drives the mock engine without the agy skill tree."""
    from bmad_loop.adapters.profile import WorkspaceTrustSpec, get_profile

    spec = WorkspaceTrustSpec(settings_path="~/.agy-test/settings.json", key="trustedWorkspaces")
    adapter.profile = replace(get_profile("claude"), workspace_trust=spec)
    return spec


def test_worktree_trust_is_seeded_before_the_dev_session(project, tmp_path, monkeypatch):
    home = _trust_home(tmp_path, monkeypatch)
    settings = home / ".agy-test" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps({"theme": "dark", "trustedWorkspaces": [str(project.repo_root)]}),
        encoding="utf-8",
    )
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    dev = wt_dev_effect(project, "1-1-a")
    seen_at_launch: list[list[str]] = []

    def dev_checking_trust(spec):
        seen_at_launch.append(json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"])
        assert str(Path(spec.cwd).resolve()) in seen_at_launch[-1]
        return dev(spec)

    engine, adapter = make_engine(
        project, [dev_checking_trust, wt_review_effect(project, "1-1-a", clean=True)]
    )
    _attach_trust_profile(adapter)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "")
    assert seen_at_launch == [[str(project.repo_root), str(wt.resolve())]]
    kinds = journal_kinds(engine)
    assert kinds.count("worktree-trust-seeded") == 1
    assert kinds.index("worktree-opened") < kinds.index("worktree-trust-seeded")
    assert list(json.loads(settings.read_text(encoding="utf-8"))) == ["theme", "trustedWorkspaces"]


def test_nested_worktree_trust_grants_the_mount_project(project, tmp_path, monkeypatch):
    """DW-484: trust is exact-path and granted to the session cwd, which a nested
    `repo_root` puts at `<mount>/app`; it is inherited from the in-place cwd's grant,
    the main project — the checkout root is deliberately NOT listed.

    Ablation: seed `worktree` again and the cwd assertion reddens on `<mount>`;
    restore `trusted_root=self.paths.repo_root` and nothing is seeded
    (`worktree-trust-unseeded`), since only the project is trusted."""
    paths = nested_repo_root_paths(project)
    home = _trust_home(tmp_path, monkeypatch)
    settings = home / ".agy-test" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"trustedWorkspaces": [str(paths.project)]}), encoding="utf-8")
    commit_sprint(paths, {"1-1-a": "ready-for-dev"})
    dev = wt_dev_effect(paths, "1-1-a", followup_review=False)
    seen_at_launch: list[tuple[str, list[str]]] = []

    def dev_checking_trust(spec):
        listed = json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"]
        seen_at_launch.append((str(Path(spec.cwd).resolve()), listed))
        return dev(spec)

    engine, adapter = make_engine(paths, [dev_checking_trust])
    _attach_trust_profile(adapter)
    engine.state.repo_root = str(paths.repo_root)  # as runsetup stamps it at run start

    summary = engine.run()

    assert summary.done == 1 and not summary.paused, journal_kinds(engine)
    [(cwd, listed)] = seen_at_launch
    wt = Path(engine.state.tasks["1-1-a"].worktree_path or "").resolve()
    assert cwd == str(wt / "app")
    assert listed == [str(paths.project), cwd]
    rows = [e for e in engine.journal.entries() if e["kind"] == "worktree-trust-seeded"]
    assert [r["path"] for r in rows] == [str(wt / "app")]


def test_worktree_trust_unseeded_when_the_root_is_untrusted(project, tmp_path, monkeypatch):
    home = _trust_home(tmp_path, monkeypatch)
    settings = home / ".agy-test" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"trustedWorkspaces": []}', encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    _attach_trust_profile(adapter)
    notified: list[tuple[str, str]] = []
    real_notify = worktree_flow.gates.notify

    def spy(policy, run_dir, title, body, *a, **k):
        notified.append((title, body))
        return real_notify(policy, run_dir, title, body, *a, **k)

    monkeypatch.setattr(worktree_flow.gates, "notify", spy)

    summary = engine.run()

    assert summary.done == 1 and not summary.paused  # a degrade, not a pause
    assert settings.read_text(encoding="utf-8") == '{"trustedWorkspaces": []}'
    rows = [e for e in engine.journal.entries() if e["kind"] == "worktree-trust-unseeded"]
    assert len(rows) == 1 and "project root is not listed" in rows[0]["reason"]
    trust_notes = [(t, b) for t, b in notified if t == "workspace trust not seeded: 1-1-a"]
    assert len(trust_notes) == 1
    body = trust_notes[0][1]
    assert "project root is not listed" in body
    assert "run `claude` once in the project root and trust it" in body


def test_reopen_seeds_trust_the_root_gained_after_provisioning(project, tmp_path, monkeypatch):
    """Resume-in-place: a unit provisioned while the root was untrusted picks up the
    grant when reopened. Ablation: drop the `seed_workspace_trust` call in
    `reopen_unit` and the worktree never lands in the list."""
    home = _trust_home(tmp_path, monkeypatch)
    settings = home / ".agy-test" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps({"trustedWorkspaces": [str(project.repo_root)]}), encoding="utf-8"
    )
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(project, [])
    _attach_trust_profile(adapter)
    from bmad_loop.workspace import open_unit_workspace

    unit = open_unit_workspace(
        project.project, project, "test-run", "1-1-a", "main", "story", engine.run_dir
    )
    task = StoryTask("1-1-a", 1, phase=Phase.DEV_VERIFY)
    task.worktree_path = str(unit.path)
    task.branch = unit.branch

    engine._reopen_unit(task)

    listed = json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"]
    assert listed == [str(project.repo_root), str(unit.path.resolve())]
    assert "worktree-trust-seeded" in journal_kinds(engine)


def test_malformed_trust_settings_escalate_before_any_session(project, tmp_path, monkeypatch):
    home = _trust_home(tmp_path, monkeypatch)
    settings = home / ".agy-test" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"trustedWorkspaces": "not-a-list"}', encoding="utf-8")
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    _attach_trust_profile(adapter)

    summary = engine.run()

    task = engine.state.tasks["1-1-a"]
    assert summary.paused and adapter.sessions == []
    assert task.phase == Phase.ESCALATED
    reason = engine.state.paused_reason or ""
    assert "cannot seed workspace trust" in reason and "not a list of strings" in reason
    assert settings.read_text(encoding="utf-8") == '{"trustedWorkspaces": "not-a-list"}'
    assert "worktree-trust-seeded" not in journal_kinds(engine)


def test_profile_without_workspace_trust_never_touches_home(project, tmp_path, monkeypatch):
    home = _trust_home(tmp_path, monkeypatch)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
    )
    attach_profile(adapter)
    monkeypatch.setattr(
        worktree_flow.workspace_trust,
        "seed",
        lambda *_a, **_k: pytest.fail("no [workspace_trust] declared: must not seed"),
    )

    summary = engine.run()

    assert summary.done == 1
    assert list(home.iterdir()) == []
    kinds = journal_kinds(engine)
    assert "worktree-trust-seeded" not in kinds and "worktree-trust-unseeded" not in kinds


# ------------------------------------------------- resolve --reverify (DW-522)


def _wt_reverify_policy(verify_cmd: str, *, env_fault_rc: int = 0, **scm) -> Policy:
    """Worktree isolation, one dev attempt, and a `[verify]` command standing in for
    an e2e suite whose container may be down."""
    return replace(
        wt_policy(limits=LimitsPolicy(max_dev_attempts=1, max_followup_reviews=99), **scm),
        verify=VerifyPolicy(commands=(verify_cmd,), env_fault_rc=env_fault_rc),
    )


def _deferred_unit_then_escalation(
    project, tmp_path, *, a_script=None, escalate_b=True, env_up=False, **scm
):
    """Story A's unit DEFERS with its worktree kept — by default because the e2e
    verify fails (the marker, outside the repo, is missing); with ``env_up`` the
    verify passes and ``a_script`` supplies the defer — and an isolated defer does
    not pause the run; then story B escalates, so the run is paused on B. Returns
    (engine, marker)."""
    install_bmad_config(project)  # `reverify_refusal` locates the code root through it
    stories = {"1-1-a": "ready-for-dev"}
    if escalate_b:
        stories["1-1-b"] = "ready-for-dev"
    commit_sprint(project, stories)
    marker = tmp_path / "container-up"
    if env_up:
        marker.write_text("up\n")
    script = list(a_script or [wt_dev_effect(project, "1-1-a", followup_review=False)])
    if escalate_b:
        script.append(_wt_escalating_dev(project, "1-1-b"))
    engine, adapter = make_engine(
        project, script, policy=_wt_reverify_policy(_file_exists_cmd(marker), **scm)
    )
    engine.run()
    a = engine.state.tasks["1-1-a"]
    assert a.phase == Phase.DEFERRED and a.worktree_path
    assert adapter.script == []  # every scripted session ran
    if escalate_b:
        assert engine.state.paused_stage == PAUSE_ESCALATION
        assert engine.state.paused_story_key == "1-1-b"
        assert engine.state.tasks["1-1-b"].phase == Phase.ESCALATED
    return engine, marker


def _state_bytes(run_dir: Path) -> bytes:
    return (run_dir / "state.json").read_bytes()


def test_reverify_kept_deferred_unit_merges_without_a_dev_session(project, tmp_path):
    """DW-522, worktree: a deferred unit whose kept work is green once the environment
    is back is re-verified in its worktree and MERGED with no dev session, while the
    escalated story the run is paused on stays escalated."""
    engine, marker = _deferred_unit_then_escalation(project, tmp_path)
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()

    marker.write_text("up\n")  # the operator restarts the container
    runs.rearm_for_reverify(
        engine.run_dir, "1-1-a", project_root=project.project, explicit_story=True
    )
    armed = load_state(engine.run_dir).tasks["1-1-a"]
    assert armed.phase == Phase.DEV_VERIFY and armed.reverify_from == "deferred"
    [row] = [e for e in Journal(engine.run_dir).entries() if e["kind"] == "story-reverify-armed"]
    assert row["branch"] == armed.branch and row["worktree"] == armed.worktree_path

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    assert summary.paused and not summary.crashed
    saved = load_state(engine.run_dir)
    assert saved.paused_stage == PAUSE_ESCALATION and saved.paused_story_key == "1-1-b"
    a = saved.tasks["1-1-a"]
    assert a.phase == Phase.DONE and a.reverify_from == "" and a.commit_sha
    assert saved.tasks["1-1-b"].phase == Phase.ESCALATED
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    kinds = journal_kinds(resumed)
    assert "resume-reverify" in kinds and "unit-merged" in kinds
    assert "resume-restart" not in kinds
    [decision] = _rows(resumed, "reverify-decision")
    assert decision["action"] == "proceed" and decision["origin"] == "deferred"


def test_reverify_kept_unit_crash_mid_review_re_verifies_and_merges(project, tmp_path):
    """DW-527, worktree: the replay of a kept unit PROCEEDs, then the host dies inside
    the review session it led to. The resume re-latches the replay in that same unit
    (`resume-reverify` with `replay: post-proceed`), the review re-runs there, and the
    unit merges — no restart discard.

    Ablation, performed: delete the `elif task.reverify_replayed:` arm of
    `Engine._finish_inflight` and the resume takes `resume-restart`, discarding the
    unit for a fresh dev re-drive; the scripted review effect then runs as that dev
    session in a fresh unit with no spec and the run crashes."""
    engine, marker = _deferred_unit_then_escalation(
        project, tmp_path, a_script=[wt_dev_effect(project, "1-1-a", followup_review=True)]
    )
    marker.write_text("up\n")
    runs.rearm_for_reverify(
        engine.run_dir, "1-1-a", project_root=project.project, explicit_story=True
    )
    unit_path = load_state(engine.run_dir).tasks["1-1-a"].worktree_path

    def crash_mid_review(spec):
        raise RuntimeError("host died mid-review")

    crashed_engine, crashed_adapter = resume_engine(project, engine, [crash_mid_review])
    assert crashed_engine.run().crashed
    assert [s.role for s in crashed_adapter.sessions] == ["review"]
    crashed = load_state(engine.run_dir).tasks["1-1-a"]
    assert crashed.phase == Phase.REVIEW_RUNNING and crashed.reverify_replayed == "deferred"

    resumed, adapter = resume_engine(
        project, crashed_engine, [wt_review_effect(project, "1-1-a", clean=True)]
    )
    summary = resumed.run()

    assert summary.paused and not summary.crashed  # still paused on escalated 1-1-b
    assert [s.role for s in adapter.sessions] == ["review"]
    assert Path(adapter.sessions[0].cwd).resolve() == Path(unit_path).resolve()
    saved = load_state(engine.run_dir)
    a = saved.tasks["1-1-a"]
    assert a.phase == Phase.DONE and a.commit_sha
    assert saved.tasks["1-1-b"].phase == Phase.ESCALATED
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    (post_replay,) = [e for e in _rows(resumed, "resume-reverify") if e.get("replay")]
    assert post_replay["replay"] == "post-proceed"
    kinds = journal_kinds(resumed)
    assert "unit-merged" in kinds and "resume-restart" not in kinds


def test_reverify_failed_replay_re_defers_and_keeps_the_worktree(project, tmp_path):
    """DW-522, worktree: replaying before the environment is back re-defers the unit
    (no retry, no session) and closes it the way the first defer did — the worktree
    and branch are kept, nothing reaches the main checkout."""
    engine, _marker = _deferred_unit_then_escalation(project, tmp_path)
    runs.rearm_for_reverify(
        engine.run_dir, "1-1-a", project_root=project.project, explicit_story=True
    )

    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    assert summary.paused and not summary.crashed
    a = load_state(engine.run_dir).tasks["1-1-a"]
    assert a.phase == Phase.DEFERRED and a.reverify_from == ""
    assert Path(a.worktree_path).is_dir() and current_branch(Path(a.worktree_path)) == a.branch
    assert branch_exists(project.project, a.branch)
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    [decision] = _rows(resumed, "reverify-decision")
    assert decision["action"] == "defer" and decision["reason"].startswith("reverify failed: ")
    kinds = journal_kinds(resumed)
    assert "unit-closed" in kinds and "unit-merged" not in kinds
    # still re-verifiable: the kept unit is the attempt it was
    assert (
        runs.reverify_refusal(
            load_state(engine.run_dir),
            a,
            "1-1-a",
            run_dir=engine.run_dir,
            project_root=project.project,
            explicit_story=True,
        )
        is None
    )


def test_reverify_carries_harvested_deferrals_once(project, tmp_path):
    """DW-522, worktree: a unit's harvested findings are carried into the main ledger
    when it DEFERS (here: its reviews never converge); a reverify that later merges
    it carries again through the merge path, which must dedupe against the defer's
    rows — one ledger row, not two."""
    script = [wt_dev_effect(project, "1-1-a", deferred=[_HARVEST_CARRY])] + [
        wt_review_effect(project, "1-1-a", clean=False, patched=1) for _ in range(3)
    ]
    engine, _ = _deferred_unit_then_escalation(project, tmp_path, a_script=script, env_up=True)
    assert [e.title for e in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]
    assert len(_harvest_carry_events(engine)) == 1

    runs.rearm_for_reverify(
        engine.run_dir, "1-1-a", project_root=project.project, explicit_story=True
    )
    resumed, adapter = resume_engine(
        project, engine, [wt_review_effect(project, "1-1-a", clean=True)]
    )
    resumed.run()

    assert [s.role for s in adapter.sessions] == ["review"]
    a = load_state(engine.run_dir).tasks["1-1-a"]
    assert a.phase == Phase.DONE and a.isolated_ledger_carried
    assert "unit-merged" in journal_kinds(resumed)
    assert [e.title for e in _main_harvest_entries(project)] == [_HARVEST_CARRY["summary"]]


def test_reverify_of_an_escalated_worktree_env_fault_merges(project, tmp_path):
    """DW-522 + DW-523, worktree: a unit whose verify exits the declared env-fault rc
    escalates at `verify:dev` with its mount kept; once the environment is back, a
    plain `rearm_for_reverify` (the pause names the story — no `--story` needed)
    merges the kept unit with no dev session and the run finishes."""
    install_bmad_config(project)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    marker = tmp_path / "container-up"
    e2e = tmp_path / "e2e.py"
    e2e.write_text(
        f"import os, sys\nsys.exit(0 if os.path.exists(r'{marker}') else 75)\n", encoding="utf-8"
    )
    policy = _wt_reverify_policy(f'"{sys.executable}" "{e2e}"', env_fault_rc=75)
    engine, _ = make_engine(
        project, [wt_dev_effect(project, "1-1-a", followup_review=False)], policy=policy
    )
    summary = engine.run()
    task = engine.state.tasks["1-1-a"]
    assert summary.paused and engine.state.paused_story_key == "1-1-a"
    assert task.phase == Phase.ESCALATED and task.env_fault_site == "verify:dev"
    assert task.worktree_path and Path(task.worktree_path).is_dir()

    marker.write_text("up\n")
    runs.rearm_for_reverify(engine.run_dir, project_root=project.project)
    resumed, adapter = resume_engine(project, engine)
    summary = resumed.run()

    assert adapter.sessions == []
    assert not summary.paused and not summary.crashed
    saved = load_state(engine.run_dir)
    assert saved.finished
    a = saved.tasks["1-1-a"]
    assert a.phase == Phase.DONE and a.env_fault_site is None
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    [decision] = _rows(resumed, "reverify-decision")
    assert decision["origin"] == "escalated" and decision["action"] == "proceed"
    assert "unit-merged" in journal_kinds(resumed)


def _refused_reverify(engine, *, explicit_story: bool, match: str) -> None:
    before = _state_bytes(engine.run_dir)
    with pytest.raises(runs.RearmError, match=match):
        runs.rearm_for_reverify(
            engine.run_dir,
            "1-1-a",
            project_root=engine.paths.project,
            explicit_story=explicit_story,
        )
    assert _state_bytes(engine.run_dir) == before


def test_reverify_refuses_a_torn_down_unit_and_names_its_patch(project, tmp_path):
    """keep_failed off tears the deferred unit's worktree down: nothing to re-verify,
    and the refusal points at the diff the teardown saved.

    Ablation: drop the `wt.is_dir()` check in `_mounted_reverify_refusal` and the
    refusal no longer names the patch (it falls to the registration check)."""
    engine, _ = _deferred_unit_then_escalation(project, tmp_path, keep_failed=False)
    assert not Path(engine.state.tasks["1-1-a"].worktree_path).exists()
    patch = engine.run_dir / "failed" / "1-1-a" / "changes.patch"
    assert patch.is_file()
    _refused_reverify(engine, explicit_story=True, match=r"is gone.*changes\.patch")


def test_reverify_refuses_a_detached_kept_unit(project, tmp_path):
    """`branch_per = "run"` detaches a kept deferred unit's HEAD; the engine's reopen
    demands the unit branch, so the re-arm refuses up front.

    Ablation: drop the `current_branch` check in `_mounted_reverify_refusal` and the
    re-arm succeeds."""
    engine, _ = _deferred_unit_then_escalation(project, tmp_path, branch_per="run")
    assert current_branch(Path(engine.state.tasks["1-1-a"].worktree_path)) == "HEAD"
    _refused_reverify(engine, explicit_story=True, match="detached HEAD")


def test_reverify_of_a_mounted_unit_needs_the_story_named_off_its_own_pause(project, tmp_path):
    """A mounted story is accepted under ANY pause stage only when the operator named
    it; unnamed, the in-place rule (the escalation pause naming this story) applies.

    Ablation: drop the pause-stage check in `reverify_refusal` and the unnamed
    re-arm succeeds."""
    engine, _ = _deferred_unit_then_escalation(project, tmp_path)
    state = load_state(engine.run_dir)
    state.paused_stage = "story-gate"  # a non-escalation pause
    save_state(engine.run_dir, state)

    _refused_reverify(engine, explicit_story=False, match="--story 1-1-a")

    # the named re-arm is admitted under the same pause
    outcome = runs.rearm_for_reverify(
        engine.run_dir, "1-1-a", project_root=project.project, explicit_story=True
    )
    assert outcome.story_key == "1-1-a"


def test_reverify_refuses_a_finished_run(project, tmp_path):
    """An isolated defer does not pause the run, so a run with nothing else to stop
    on FINISHES with the unit deferred — there is no resume to replay on, named
    story or not.

    Ablation: drop the not-paused check in `reverify_refusal` and the named re-arm
    succeeds."""
    engine, _ = _deferred_unit_then_escalation(project, tmp_path, escalate_b=False)
    assert load_state(engine.run_dir).finished
    _refused_reverify(engine, explicit_story=True, match="is not paused")


# ------------------------- resolve <finished-run> --reverify --story (DW-525)


def _finished_kept_unit(project, tmp_path, **scm):
    """A FINISHED isolated run whose deferred unit 1-1-a kept its worktree and branch
    (the verify marker was missing), with the base skills installed and a policy.toml
    on disk matching the run's — what `resolve`'s preflights and the replay run's
    resume read. Returns (engine, marker); the marker is still missing."""
    from conftest import install_base_skills

    install_base_skills(project)  # committed by the helper's `commit_sprint`
    engine, marker = _deferred_unit_then_escalation(project, tmp_path, escalate_b=False, **scm)
    assert load_state(engine.run_dir).finished
    scm_rows = "".join(f"{k} = {json.dumps(v)}\n" for k, v in scm.items())
    (project.project / ".bmad-loop" / "policy.toml").write_text(
        '[gates]\nmode = "none"\n[notify]\ndesktop = false\nfile = true\n'
        f'[scm]\nisolation = "worktree"\n{scm_rows}'
        "[limits]\nmax_dev_attempts = 1\nmax_followup_reviews = 99\n"
        f"[verify]\ncommands = [{json.dumps(_file_exists_cmd(marker))}]\n",
        encoding="utf-8",
    )
    return engine, marker


def _resolve_finished(project, engine, *extra):
    from bmad_loop import cli

    return cli.main(
        [
            "resolve",
            "--project",
            str(project.project),
            engine.run_dir.name,
            "--reverify",
            *extra,
        ]
    )


def _mock_adapters(monkeypatch) -> list[MockAdapter]:
    """Stub the CLI's adapter build with script-less mocks; returns the box the
    built adapters land in, so a test can assert no session ran."""
    from bmad_loop import cli

    built: list[MockAdapter] = []

    def make(*_a, **_k):
        adapters = {role: MockAdapter([]) for role in cli.ROLES}
        built.extend(adapters.values())
        return adapters

    monkeypatch.setattr(cli, "_make_adapters", make)
    return built


def _replay_dirs(engine) -> list[Path]:
    return sorted(p for p in engine.run_dir.parent.iterdir() if p != engine.run_dir)


def test_resolve_finished_run_replays_the_kept_unit_in_a_new_run(
    project, tmp_path, monkeypatch, capsys
):
    """DW-525 end to end: a finished isolated run's kept DEFERRED unit, once the
    environment is back, is replayed by `resolve <run> --reverify --story K --resume`
    in a NEW replay run that merges the unit into the target branch and finishes —
    no dev session — while the finished run's state.json stays byte-identical and its
    journal gains only the `unit-replay-handoff` pointer. A second replay of the same
    unit refuses: its journal hand-off names the replay run (the double-replay
    guard; the locked lease scan covers the window before that row lands)."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    branch = engine.state.tasks["1-1-a"].branch
    marker.write_text("up\n")  # the operator restarts the container
    built = _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0

    assert _state_bytes(engine.run_dir) == finished_before
    assert load_state(engine.run_dir).finished
    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    assert replay.replay_of == engine.run_dir.name and replay.finished and not replay.paused
    a = replay.tasks["1-1-a"]
    assert a.phase == Phase.DONE and a.commit_sha and a.reverify_from == ""
    assert list(replay.tasks) == ["1-1-a"]
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") == "done"
    assert all(adapter.sessions == [] for adapter in built)
    assert not unit.exists()  # replayed in place, then torn down in the origin at merge
    assert not runs.lease_held(engine.run_dir)  # the replay finished: released
    replay_rows = Journal(replay_dir).entries()
    assert replay_rows[0]["kind"] == "unit-replay-start"
    assert replay_rows[0]["replay_of"] == engine.run_dir.name
    assert replay_rows[0]["branch"] == branch and replay_rows[0]["from_worktree"] == str(unit)
    kinds = [e["kind"] for e in replay_rows]
    assert "resume-reverify" in kinds and "unit-merged" in kinds and "run-complete" in kinds
    assert "story-start" not in kinds  # `_loop` picked nothing else
    handoff = Journal(engine.run_dir).entries()[-1]
    assert handoff["kind"] == "unit-replay-handoff"
    assert handoff["replay_run"] == replay_dir.name and handoff["story_key"] == "1-1-a"

    # the finished run no longer holds the unit: a second replay refuses, naming the
    # replay run that owns it (not "gone"), and mints nothing
    capsys.readouterr()
    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 1
    err = capsys.readouterr().err
    assert f"handed to replay run {replay_dir.name}" in err and "is gone" not in err
    assert _replay_dirs(engine) == [replay_dir]
    assert _state_bytes(engine.run_dir) == finished_before


def test_resolve_finished_run_refuses_a_replay_under_parallel_tickets_before_minting(
    project, tmp_path, monkeypatch, capsys
):
    """A replay run is a sprint-status story run, which the resume refuses under
    `[scm] max_parallel > 1`. The finished-run replay judges that refusal with its
    other resume preflights, BEFORE the mint: nothing is minted, the kept
    worktree stays where it was and the finished run is byte-identical, so
    lowering max_parallel and replaying again still works.

    Ablation (performed): drop the `_reject_parallel_source` preflight from
    `cli._resolve_reverify_finished` — a replay run is minted borrowing the kept
    worktree, its resume then refuses, and this FAILS."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    policy_file = project.project / ".bmad-loop" / "policy.toml"
    policy_file.write_text(
        policy_file.read_text(encoding="utf-8").replace(
            '[scm]\nisolation = "worktree"\n',
            '[scm]\nisolation = "worktree"\nbranch_per = "story"\n'
            'merge_strategy = "merge"\nmax_parallel = 2\n',
        )
        + '[stories]\nsource = "tickets"\n',
        encoding="utf-8",
    )
    finished_before = _state_bytes(engine.run_dir)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    marker.write_text("up\n")
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 1

    err = capsys.readouterr().err
    assert "[scm] max_parallel = 2 runs tickets only" in err
    assert _replay_dirs(engine) == []
    assert unit.is_dir()
    assert _state_bytes(engine.run_dir) == finished_before


def test_a_launched_replay_refused_after_the_mint_journals_into_the_replay_run(
    project, tmp_path, monkeypatch, capsys
):
    """#925: a TUI-launched replay whose resume refuses before accepting the minted
    run journals that refusal into the replay run — the one left paused — not the
    finished run it was minted from.

    Ablation: drop `args.run_id = replay_id` and the entry lands in the finished
    run."""
    from bmad_loop import cli

    engine, marker = _finished_kept_unit(project, tmp_path)
    marker.write_text("up\n")

    def drifted(_project, _run_dir, **_k):
        print("a skill changed since the preflight", file=sys.stderr)
        return 1

    monkeypatch.setattr(cli, "_prepare_resume_locked", drifted)
    argv = ["resolve", "--project", str(project.project), engine.run_dir.name, "--reverify"]
    assert cli.main(["--ctl-launch", *argv, "--story", "1-1-a", "--resume"]) == 1
    capsys.readouterr()

    [replay_dir] = _replay_dirs(engine)

    def refusals(run_dir):
        return [e for e in Journal(run_dir).entries() if e["kind"] == "ctl-window-claim-failed"]

    [entry] = refusals(replay_dir)
    assert "a skill changed since the preflight" in entry["error"]
    assert refusals(engine.run_dir) == []


def test_resolve_finished_run_replays_the_kept_unit_of_a_moved_project(
    project, tmp_path, monkeypatch, capsys
):
    """A finished run is never re-stamped, so after a project rename its records name
    the launch-time tree. The replay locates the kept worktree and the project-owned
    code root on the live project: it mints, borrows the real worktree in place and
    merges — not refused as a changed `repo_root`, nor leasing a path that no longer
    exists. The task's absolute spellings into the launch-time tree are re-homed onto
    the live one.

    Ablation, each rebase alone: the `code_root=` passed to `_reverify_root_refusal`
    (refused as a changed `repo_root`); `live_project=` passed to
    `_mounted_reverify_refusal` (refused as "gone"); the CLI's `wt` (HEAD unreadable);
    `src` or `code_root` in `mint_replay_run` (no lender, or the re-proof fails); and
    re-homing from the
    live `src` instead of `recorded_src` (the replay re-defers on a spec path it
    cannot find)."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    _record_launch_under(engine.run_dir, tmp_path / "renamed-away")
    marker.write_text("up\n")
    _mock_adapters(monkeypatch)

    assert (
        _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0
    ), capsys.readouterr().err

    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    assert replay.finished and not replay.paused
    assert replay.tasks["1-1-a"].phase == Phase.DONE
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not unit.exists()
    start = Journal(replay_dir).entries()[0]
    assert start["kind"] == "unit-replay-start" and start["from_worktree"] == str(unit)
    assert start["worktree"] == str(unit)  # in place, on the live project
    handoff = Journal(engine.run_dir).entries()[-1]
    assert handoff["kind"] == "unit-replay-handoff" and handoff["from_worktree"] == str(unit)


def test_resolve_finished_run_no_resume_leaves_the_replay_resumable(
    project, tmp_path, monkeypatch, capsys
):
    """`--no-resume` mints the replay run — worktree borrowed in place, task latched —
    and leaves it neither paused nor finished, naming the resume gesture; the
    finished run is untouched apart from its handoff pointer."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    old_unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--no-resume") == 0

    [replay_dir] = _replay_dirs(engine)
    assert f"resume when ready: bmad-loop resume {replay_dir.name}" in capsys.readouterr().out
    replay = load_state(replay_dir)
    assert not replay.finished and not replay.paused
    a = replay.tasks["1-1-a"]
    assert a.phase == Phase.DEV_VERIFY and a.reverify_from == "deferred"
    assert Path(a.worktree_path) == old_unit and old_unit.is_dir()
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]
    assert current_branch(Path(a.worktree_path)) == a.branch
    assert _state_bytes(engine.run_dir) == finished_before


def test_resolve_finished_run_without_story_errors(project, tmp_path, monkeypatch, capsys):
    """No `--story`: refused naming the flag, nothing minted, nothing moved."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)

    assert _resolve_finished(project, engine, "--resume") == 1

    assert "--story <key>" in capsys.readouterr().err
    assert _replay_dirs(engine) == [] and unit.is_dir()
    assert _state_bytes(engine.run_dir) == finished_before


def test_resolve_finished_run_refuses_a_story_already_done_on_the_board(
    project, tmp_path, monkeypatch, capsys
):
    """A later run re-drove and finished 1-1-a, so the main checkout's board says done:
    the kept unit is superseded work, refused before any prompt or mint (DW-533).

    Ablation: delete the `board_status == "done"` check in
    `runs.standalone_replay_refusal` and a replay run is minted."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    set_sprint(project, "1-1-a", "done")
    # committed, so the clean-checkout preflight behind the gate would admit the replay
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "1-1-a done by a later run")
    finished_before = _state_bytes(engine.run_dir)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    built = _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 1

    err = capsys.readouterr().err
    assert "story 1-1-a is already done on the sprint board" in err
    assert "recover the work by hand" in err
    assert _replay_dirs(engine) == [] and unit.is_dir()
    assert built == []
    assert _state_bytes(engine.run_dir) == finished_before


def _mint_replay_then_resume(project, engine, marker, monkeypatch, board_edit) -> Path:
    """Mint a replay of 1-1-a with `--no-resume`, let `board_edit` change the main
    checkout (committed, as a later run's merge would leave it), then resume the
    replay run with the environment back. Returns the replay run's dir."""
    from bmad_loop import cli

    _mock_adapters(monkeypatch)
    assert _resolve_finished(project, engine, "--story", "1-1-a", "--no-resume") == 0
    [replay_dir] = _replay_dirs(engine)
    board_edit()
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "board moved while the replay waited")
    marker.write_text("up\n")
    cli.main(["resume", "--project", str(project.project), replay_dir.name])
    return replay_dir


def _assert_replay_merge_refused(project, replay_dir) -> dict:
    """The replay run paused on 1-1-a escalated, its branch kept and its worktree kept
    in place in the origin run, its change kept off the target. Returns the refusal
    row."""
    replay = load_state(replay_dir)
    a = replay.tasks["1-1-a"]
    assert not replay.finished and replay.paused_stage == PAUSE_ESCALATION
    assert a.phase == Phase.ESCALATED
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    assert git(project.project, "rev-parse", "--verify", "-q", f"refs/heads/{a.branch}")
    assert Path(a.worktree_path).is_dir()
    rows = Journal(replay_dir).entries()
    kinds = [e["kind"] for e in rows]
    assert "unit-merged" not in kinds
    [refused] = [e for e in rows if e["kind"] == "replay-merge-refused"]
    assert refused["story_key"] == "1-1-a" and refused["replay_of"]
    [escalated] = [e for e in rows if e["kind"] == "story-escalated"]
    assert f"recover the work by hand from branch {a.branch!r}" in escalated["reason"]
    return refused


def test_replay_run_does_not_merge_a_story_done_on_the_board_since_mint(
    project, tmp_path, monkeypatch
):
    """A replay minted with `--no-resume` waits; meanwhile another run finishes 1-1-a
    and the main board says done. The resume replays and commits the unit, then
    re-reads the main board before the merge and keeps the unit instead (DW-534).

    Ablation: delete the `status != "done"` return's done arm in
    `WorktreeFlow.refuse_superseded_replay` (return unconditionally on a read) and
    the unit merges over the finished story."""
    engine, marker = _finished_kept_unit(project, tmp_path)

    replay_dir = _mint_replay_then_resume(
        project, engine, marker, monkeypatch, lambda: set_sprint(project, "1-1-a", "done")
    )

    refused = _assert_replay_merge_refused(project, replay_dir)
    assert refused["status"] == "done" and refused["error"] is None
    assert load_state(replay_dir).tasks["1-1-a"].commit_sha  # replayed, then held back
    [escalated] = [e for e in Journal(replay_dir).entries() if e["kind"] == "story-escalated"]
    assert "story 1-1-a is already done on the sprint board" in escalated["reason"]


def test_replay_run_does_not_merge_over_an_unreadable_board(project, tmp_path, monkeypatch):
    """The main board cannot be read when the replay reaches its merge, so the done
    question cannot be answered: the merge fails closed the same way (DW-534). The
    read is faulted rather than the file corrupted: any edit to the tracked board
    conflicts with the unit's own board commit, which would refuse the merge anyway.

    Ablation: make `refuse_superseded_replay`'s except arm `return` and the unit
    merges."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    main_board = project.sprint_status.resolve()
    real_story_status = sprintstatus.story_status

    from bmad_loop import cli

    faulted = [True]

    def story_status(path, key):
        if faulted[0] and Path(path).resolve() == main_board:
            raise sprintstatus.SprintStatusError(f"{path}: unreadable (test fault)")
        return real_story_status(path, key)

    def fault_main_board():
        # after the mint, whose own DW-533 gate reads the same board
        monkeypatch.setattr(sprintstatus, "story_status", story_status)
        (project.project / "other.txt").write_text("a later run\n", encoding="utf-8")

    replay_dir = _mint_replay_then_resume(project, engine, marker, monkeypatch, fault_main_board)

    refused = _assert_replay_merge_refused(project, replay_dir)
    assert refused["status"] is None and "unreadable (test fault)" in refused["error"]
    [escalated] = [e for e in Journal(replay_dir).entries() if e["kind"] == "story-escalated"]
    assert "cannot read the sprint board" in escalated["reason"]
    assert f"bmad-loop resolve {replay_dir.name} --adopt-branch" in escalated["reason"]

    # the remedy the reason names: with the board readable again, adopting the kept
    # branch re-asks the board (not done) and merges the replayed work
    faulted[0] = False
    runs.adopt_escalated_branch(replay_dir, "1-1-a")
    # the first resume ran in this process, so its engine.pid reads as live
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    cli.main(["resume", "--project", str(project.project), replay_dir.name])
    replay = load_state(replay_dir)
    assert replay.finished and replay.tasks["1-1-a"].phase == Phase.DONE
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


@pytest.mark.parametrize(
    ("replay", "first_integration", "asked"),
    [(False, False, True), (True, True, True), (True, False, False)],
    ids=["integrate", "terminal-first-integration", "merge-in-flight"],
)
def test_merge_local_asks_the_replay_board_gate_only_before_a_merge_starts(
    project, monkeypatch, replay, first_integration, asked
):
    """`merge_local` asks `refuse_superseded_replay` before a fresh merge, including
    the DW-385 terminal-unit arm (`first_integration`), but never on a resume replay
    of a merge already in flight, which a refusal could strand half-landed (DW-534).

    Ablation: narrow the call-site guard to `if not replay:` and the
    terminal-first-integration row fails; widen it to every call and the
    merge-in-flight row fails."""
    engine, _ = make_engine(project, [])
    flow = engine._worktree_flow
    task = StoryTask(story_key="1-1-a", epic=1, phase=Phase.DONE, commit_sha="0" * 40)

    class Asked(Exception):
        pass

    class Merging(Exception):
        pass

    def gate(_task, _unit):
        raise Asked

    def past_the_gate(*_a, **_k):
        raise Merging

    monkeypatch.setattr(flow, "refuse_superseded_replay", gate)
    monkeypatch.setattr(verify, "rev_parse_head", past_the_gate)
    monkeypatch.setattr(flow, "prepare_publication", past_the_gate)
    monkeypatch.setattr(flow, "_emit", lambda *_a, **_k: None)
    unit = types.SimpleNamespace(path=project.project, branch="b", workspace=None)

    with pytest.raises(Asked if asked else Merging):
        flow.merge_local(task, unit, replay=replay, first_integration=first_integration)


def test_replay_run_pauses_while_the_main_checkout_is_off_its_target(
    project, tmp_path, monkeypatch
):
    """A replay minted with `--no-resume` pins the target branch the mint checked;
    the operator then checks out another branch before resuming. `merge_branch`
    merges into whatever is checked out, so the merge pauses instead, the unit kept
    and the task still DONE, and once the target is back a plain resume merges it.

    Ablation: drop the `require_target_checked_out` call from `merge_local` and the
    unit lands on the other branch."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    target = engine.state.target_branch
    assert target

    def check_out_another_branch():
        git(project.project, "checkout", "-q", "-b", "elsewhere")
        (project.project / "other.txt").write_text("work on another branch\n", encoding="utf-8")

    replay_dir = _mint_replay_then_resume(
        project, engine, marker, monkeypatch, check_out_another_branch
    )

    replay = load_state(replay_dir)
    a = replay.tasks["1-1-a"]
    assert not replay.finished and replay.paused_stage == PAUSE_ESCALATION
    assert a.phase == Phase.BUILT and Path(a.worktree_path).is_dir()
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    rows = Journal(replay_dir).entries()
    assert "unit-merged" not in [e["kind"] for e in rows]
    [refused] = [e for e in rows if e["kind"] == "merge-target-not-checked-out"]
    assert refused["target_branch"] == target and refused["checked_out_branch"] == "elsewhere"
    assert f"`git checkout {target}`" in replay.paused_reason

    from bmad_loop import cli

    git(project.project, "checkout", "-q", target)
    # the first resume ran in this process, so its engine.pid reads as live
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    cli.main(["resume", "--project", str(project.project), replay_dir.name])
    replay = load_state(replay_dir)
    assert replay.finished and replay.tasks["1-1-a"].phase == Phase.DONE
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert "change for 1-1-a" not in git(project.project, "show", "elsewhere:src.txt")


def test_replay_run_still_merges_a_story_not_done_on_the_board(project, tmp_path, monkeypatch):
    """Control: another run's commit lands while the replay waits but leaves 1-1-a
    short of done on the main board, so the resumed replay still merges (DW-534
    refuses only a done row)."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    assert sprintstatus.story_status(project.sprint_status, "1-1-a") != "done"

    replay_dir = _mint_replay_then_resume(
        project,
        engine,
        marker,
        monkeypatch,
        lambda: (project.project / "other.txt").write_text("a later run\n", encoding="utf-8"),
    )

    replay = load_state(replay_dir)
    assert replay.finished and replay.tasks["1-1-a"].phase == Phase.DONE
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    kinds = [e["kind"] for e in Journal(replay_dir).entries()]
    assert "unit-merged" in kinds and "replay-merge-refused" not in kinds


def test_resolve_finished_run_replay_re_defers_and_keeps_the_unit_in_the_origin(
    project, tmp_path, monkeypatch
):
    """A replay before the environment is back re-defers the unit; the replay run
    finishes with the unit DEFERRED and its worktree kept in place in the ORIGIN run
    (which lent it), so the replay run itself is replayable in turn."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0

    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    a = replay.tasks["1-1-a"]
    assert replay.finished and a.phase == Phase.DEFERRED
    assert Path(a.worktree_path).is_dir()
    assert Path(a.worktree_path).parent == engine.run_dir / "worktrees"
    assert (engine.run_dir / runs.MOUNT_LEASES_DIR / replay_dir.name).is_file()
    assert not runs.lease_held(engine.run_dir)  # the replay finished: released
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    assert (
        runs.standalone_replay_refusal(
            replay, a, "1-1-a", run_dir=replay_dir, project_root=project.project
        )
        is None
    )


def test_resolve_finished_run_replay_that_escalates_leaves_the_replay_run_paused(
    project, tmp_path, monkeypatch
):
    """A replay whose verify fails on a resolved re-drive re-escalates rather than
    re-defers (`escalation.decide_reverify`): the REPLAY run ends paused at that
    escalation, resumable by the ordinary `resolve`, with the unit's worktree kept
    in place in the finished run, which the replay's lease holds — and the finished
    run stays finished, its state.json untouched."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished = load_state(engine.run_dir)
    finished.tasks["1-1-a"].resolved_redrive = True
    save_state(engine.run_dir, finished)
    finished_before = _state_bytes(engine.run_dir)
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0

    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    a = replay.tasks["1-1-a"]
    assert not replay.finished and replay.paused_stage == PAUSE_ESCALATION
    assert replay.paused_story_key == "1-1-a" and a.phase == Phase.ESCALATED
    assert Path(a.worktree_path).is_dir()
    assert Path(a.worktree_path).parent == engine.run_dir / "worktrees"
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]
    assert not runs.reclaimable(engine.run_dir)
    assert _state_bytes(engine.run_dir) == finished_before
    assert load_state(engine.run_dir).finished


def _re_deferred_replay(project, tmp_path, monkeypatch):
    """A finished origin run O and a finished replay run R1 of its kept unit that
    re-deferred (the environment is still down), the tree kept in place in O.
    R1's engine ran in this process, so liveness reads dead. Returns (origin
    engine, R1's dir)."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    _mock_adapters(monkeypatch)
    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0
    [r1] = _replay_dirs(engine)
    assert load_state(r1).finished and load_state(r1).tasks["1-1-a"].phase == Phase.DEFERRED
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    return engine, r1


def _mint_from(project, engine, run_dir: Path) -> Path:
    from bmad_loop import unitreplay

    return unitreplay.mint_replay_run(
        project=project.project,
        paths=project,
        policy=engine.policy,
        finished_run_dir=run_dir,
        story_key="1-1-a",
        expected_generation=load_state(run_dir).tasks["1-1-a"].generation,
        trusted_config_digest="pin",
    )


def test_chained_replay_leases_the_physical_holder(project, tmp_path, monkeypatch):
    """A replay of a replay (O → R1 → R2) borrows the tree O still physically
    holds: R2's lease is written into O — found from the mount path, not from
    `replay_of` — so O stays held while R2 is unfinished, though R1 has finished.

    Ablation (performed): lease into ``finished_run_dir`` (R1) — O holds no lease
    for R2, is reclaimable under it, and this FAILS."""
    engine, r1 = _re_deferred_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(r1).tasks["1-1-a"].worktree_path)
    assert unit.parent == engine.run_dir / "worktrees"
    assert not runs.lease_held(engine.run_dir)  # R1 finished: its lease released

    r2 = _mint_from(project, engine, r1)

    assert load_state(r2).replay_of == r1.name
    assert load_state(r2).tasks["1-1-a"].worktree_path == str(unit)
    assert (engine.run_dir / runs.MOUNT_LEASES_DIR / r2.name).is_file()
    assert not (r1 / runs.MOUNT_LEASES_DIR).exists()
    assert runs.lease_borrowers(engine.run_dir) == [r2.name]
    assert not runs.reclaimable(engine.run_dir)
    handoff = Journal(r1).entries()[-1]
    assert handoff["kind"] == "unit-replay-handoff" and handoff["replay_run"] == r2.name


def test_replay_of_the_origin_refuses_a_live_chained_replay_of_the_same_tree(
    project, tmp_path, monkeypatch
):
    """O lends its tree to R1, R1 re-defers and R2 replays R1 — R2's lease in O
    names R1 as its source. With R1 deleted and O's hand-off row gone (the journal
    scan skips an unreadable journal), a replay of O passes the same-source scan,
    so the lease scan also refuses any lease of the same unit whose borrower still
    needs the tree, and mints nothing.

    Ablation (performed): skip every lease whose ``replay_of`` differs in
    `_refuse_leased_rival` — the second replay is minted over R2's tree and
    `pytest.raises` FAILS."""
    from bmad_loop import unitreplay

    engine, r1 = _re_deferred_replay(project, tmp_path, monkeypatch)
    r2 = _mint_from(project, engine, r1)
    shutil.rmtree(r1)
    journal = engine.run_dir / "journal.jsonl"
    rows = journal.read_text(encoding="utf-8").splitlines(keepends=True)
    journal.write_text(
        "".join(r for r in rows if json.loads(r).get("kind") != "unit-replay-handoff"),
        encoding="utf-8",
    )

    with pytest.raises(unitreplay.ReplayError, match=f"handed to replay run {r2.name}"):
        _mint_from(project, engine, engine.run_dir)

    assert _replay_dirs(engine) == [r2]
    assert runs.lease_borrowers(engine.run_dir) == [r2.name]


def test_chained_replay_notice_names_the_run_that_holds_the_tree(
    project, tmp_path, monkeypatch, capsys
):
    """`resolve <R1> --reverify` for a replay of a replay holds O — the run whose
    ``worktrees/`` holds the tree — not R1, so its notice names O as the run
    cleanup spares."""
    from bmad_loop import cli

    engine, r1 = _re_deferred_replay(project, tmp_path, monkeypatch)
    capsys.readouterr()

    rc = cli.main(
        [
            "resolve",
            "--project",
            str(project.project),
            r1.name,
            "--reverify",
            "--story",
            "1-1-a",
            "--no-resume",
        ]
    )

    assert rc == 0, capsys.readouterr().err
    err = " ".join(capsys.readouterr().err.split())
    assert f"run {engine.run_dir.name}, which holds that worktree, is held from cleanup" in err
    assert f"run {r1.name} is held from cleanup" not in err


@pytest.mark.parametrize("chained", [False, True], ids=["direct", "chained"])
def test_replay_lease_is_written_under_the_holders_lock(project, tmp_path, monkeypatch, chained):
    """Every lease-gated removal (delete, archive, the reclaim, `clean`) reads the
    lease under the holder's state lock, so the mint writes the lease and re-proves
    the mount under that lock too — the origin's for a replay of a replay, though
    the mint was asked to replay R1. Probed with `platform_util.file_lock` on the
    origin's own sidecar, not `state_lock`, whose thread-local reentrancy would
    re-enter it.

    Ablation (performed): write the chained lease under R1's lock only — the
    origin's lock was free at the lease write and this FAILED."""
    if chained:
        engine, finished = _re_deferred_replay(project, tmp_path, monkeypatch)
    else:
        engine, _marker = _finished_kept_unit(project, tmp_path)
        finished = engine.run_dir
    lock_path = runs.lock_path_for(engine.run_dir / "state.json", follow_final_symlink=False)
    probes: list[bool] = []
    real_write = runs.write_mount_lease

    def write(lender, **kwargs):
        try:
            with platform_util.file_lock(lock_path, blocking=False):
                probes.append(False)
        except platform_util.LockUnavailableError:
            probes.append(True)
        return real_write(lender, **kwargs)

    monkeypatch.setattr(runs, "write_mount_lease", write)

    replay = _mint_from(project, engine, finished)

    assert probes == [True], "the origin's state lock was held at the lease write"
    assert runs.lease_borrowers(engine.run_dir) == [replay.name]


def test_chained_replay_from_a_legacy_replay_leases_it(project, tmp_path, monkeypatch):
    """A replay run an older binary minted moved the tree under its own
    ``worktrees/``: it is the physical holder, so a replay of it leases it, not
    the origin it came from."""
    engine, r1 = _re_deferred_replay(project, tmp_path, monkeypatch)
    moved = _as_legacy_moved_replay(project, engine.run_dir, r1)

    r2 = _mint_from(project, engine, r1)

    assert load_state(r2).tasks["1-1-a"].worktree_path == str(moved)
    assert runs.lease_borrowers(r1) == [r2.name]
    assert runs.read_mount_leases(engine.run_dir) == []  # R1's own lease was dropped
    assert runs.lease_held(r1) and not runs.lease_held(engine.run_dir)


def test_replay_landing_tears_down_the_lent_mount(project, tmp_path, monkeypatch):
    """A replay that passes and merges tears its unit down in the origin that lent
    it: with every `git worktree remove` failing, the rmtree fallback is confined
    to the lender's ``worktrees/`` through the lease
    (`WorktreeFlow.mount_confinement_root`), so the tree is reclaimed rather than
    refused as outside the replay run's own dir.

    Ablation (performed): drop the lease arm of `mount_confinement_root` — the
    fallback refuses the rmtree, the tree survives and this FAILS."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    marker.write_text("up\n")
    _mock_adapters(monkeypatch)
    _always_fail_worktree_remove(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 0

    [replay_dir] = _replay_dirs(engine)
    replay = load_state(replay_dir)
    assert replay.finished and replay.tasks["1-1-a"].phase == Phase.DONE
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not unit.exists()
    assert "rmtree refused" not in json.dumps(Journal(replay_dir).entries())
    assert not runs.lease_held(engine.run_dir)


@pytest.mark.parametrize(
    ("dirty", "fragment"),
    [("checkout", "git checkout"), ("edit", "commit or stash")],
    ids=["off-target-branch", "dirty-checkout"],
)
def test_resolve_finished_run_refuses_an_unready_main_checkout(
    project, tmp_path, monkeypatch, capsys, dirty, fragment
):
    """The unit merges into the main checkout, so it must be clean and on the run's
    target branch before anything is minted.

    Ablation: delete the on-target (resp. clean) check in
    `cli._resolve_reverify_finished` and the replay is minted."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    if dirty == "checkout":
        git(project.project, "checkout", "-q", "-b", "elsewhere")
    else:
        (project.project / "src.txt").write_text("operator edit\n")
    monkeypatch.setattr(
        "bmad_loop.cli._confirm", lambda _q: pytest.fail("prompted for a refused replay")
    )

    assert _resolve_finished(project, engine, "--story", "1-1-a") == 1

    assert fragment in capsys.readouterr().err
    assert _replay_dirs(engine) == []
    assert Path(engine.state.tasks["1-1-a"].worktree_path).is_dir()
    assert _state_bytes(engine.run_dir) == finished_before


def test_resolve_finished_run_confirm_declined_creates_nothing(
    project, tmp_path, monkeypatch, capsys
):
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    monkeypatch.setattr("bmad_loop.cli._confirm", lambda _q: False)

    assert _resolve_finished(project, engine, "--story", "1-1-a") == 0

    captured = capsys.readouterr()
    assert "NEW replay run" in captured.err and "stays finished" in captured.err
    assert "cancelled" in captured.out
    assert _replay_dirs(engine) == []
    assert Path(engine.state.tasks["1-1-a"].worktree_path).is_dir()
    assert _state_bytes(engine.run_dir) == finished_before


def test_resolve_finished_run_force_admits_an_unknown_liveness(project, tmp_path, monkeypatch):
    """`--force` reaches the mint's locked re-check: an unverifiable engine liveness
    on the finished run still mints the replay run."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "unknown")
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--no-resume", "--force") == 0

    [replay_dir] = _replay_dirs(engine)
    assert load_state(replay_dir).replay_of == engine.run_dir.name


def _drop_base_skills(project, _monkeypatch):
    for tree in (".claude/skills", ".agents/skills"):
        shutil.rmtree(project.project / tree)


def _isolation_conflict(_project, monkeypatch):
    from bmad_loop import bmadconfig

    monkeypatch.setattr(
        bmadconfig, "worktree_isolation_conflict", lambda *_a: "error: isolation conflict"
    )


def _under_floor_git(_project, monkeypatch):
    import subprocess

    real = verify.git_bytes

    def fake(repo, *args, timeout_s=None):
        if args == ("version",):
            return subprocess.CompletedProcess(
                args=["git", "version"], returncode=0, stdout=b"git version 2.25.1\n", stderr=b""
            )
        return real(repo, *args, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "git_bytes", fake)


def _ungranted_enabled_plugin(project, _monkeypatch):
    # #496/#497: an `enabled` project plugin with no grant is a fatal verdict
    pdir = project.project / ".bmad-loop" / "plugins" / "rogue"
    pdir.mkdir(parents=True)
    (pdir / "plugin.toml").write_text(
        '[plugin]\nname = "rogue"\napi_version = 1\n[hooks.pre_run]\ncmd = "echo hi"\n',
        encoding="utf-8",
    )
    # committed, so the clean-checkout gate behind the mint cannot refuse in its place
    git(project.project, "add", str(pdir))
    git(project.project, "commit", "-q", "-m", "rogue plugin")
    with (project.project / ".bmad-loop" / "policy.toml").open("a", encoding="utf-8") as fh:
        fh.write('[plugins]\nenabled = ["rogue"]\n')


@pytest.mark.parametrize(
    "arrange",
    [_drop_base_skills, _isolation_conflict, _under_floor_git, _ungranted_enabled_plugin],
    ids=["missing-skill", "isolation", "git-floor", "plugin-trust"],
)
def test_resolve_finished_run_preflight_refusal_mints_nothing(
    project, tmp_path, monkeypatch, arrange
):
    """A resume preflight the replay run would fail refuses BEFORE anything is
    minted, so no replay run is left holding the kept worktree."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    finished_before = _state_bytes(engine.run_dir)
    unit = Path(engine.state.tasks["1-1-a"].worktree_path)
    arrange(project, monkeypatch)
    _mock_adapters(monkeypatch)

    assert _resolve_finished(project, engine, "--story", "1-1-a", "--resume") == 1

    assert _replay_dirs(engine) == []
    assert unit.is_dir()
    assert _state_bytes(engine.run_dir) == finished_before


# ------------------------- resolve <replay-run> --abandon (DW-535)


def _escalated_replay(project, tmp_path, monkeypatch):
    """A replay run paused because DW-534 refused its merge (1-1-a done on the main
    board since the mint), with engine liveness reading dead (the resume ran in this
    process). Returns (origin engine, replay dir)."""
    engine, marker = _finished_kept_unit(project, tmp_path)
    replay_dir = _mint_replay_then_resume(
        project, engine, marker, monkeypatch, lambda: set_sprint(project, "1-1-a", "done")
    )
    _assert_replay_merge_refused(project, replay_dir)
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    # The removal guard's real `list-sessions` reports a failed query through
    # `warn` — under a loaded xdist leg that note lands in the exact-notes
    # assertions of the delete tests. No session is live here; answer so.
    monkeypatch.setattr(runs, "mux_sessions", lambda *, on_fault=None: [])
    return engine, replay_dir


def _as_legacy_moved_replay(project, origin_dir: Path, replay_dir: Path) -> Path:
    """Re-shape the in-place replay run at ``replay_dir`` as one an older binary
    minted: its kept tree `git worktree move`d from ``origin_dir`` under the replay
    run's OWN ``worktrees/`` (the task's path and spec spellings re-homed there, its
    inode unchanged) and no mount lease in the origin. Returns the moved tree."""
    from bmad_loop.unitreplay import rehomed

    state = load_state(replay_dir)
    task = state.tasks["1-1-a"]
    src = Path(task.worktree_path)
    assert src.parent == origin_dir / "worktrees"
    dst = replay_dir / "worktrees" / src.name
    dst.parent.mkdir()
    git(project.project, "worktree", "move", str(src), str(dst))
    (origin_dir / runs.MOUNT_LEASES_DIR / replay_dir.name).unlink()
    task.worktree_path = str(dst)
    task.spec_file = rehomed(task.spec_file, src, dst)
    task.dispatched_spec_file = rehomed(task.dispatched_spec_file, src, dst)
    for record in task.sessions:
        if record.result_json is not None and isinstance(record.result_json.get("spec_file"), str):
            record.result_json["spec_file"] = rehomed(record.result_json["spec_file"], src, dst)
    save_state(replay_dir, state)
    return dst


def _legacy_escalated_replay(project, tmp_path, monkeypatch):
    """`_escalated_replay` in the legacy moved shape (`_as_legacy_moved_replay`).
    Returns (origin engine, replay dir)."""
    engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    _as_legacy_moved_replay(project, engine.run_dir, replay_dir)
    return engine, replay_dir


def _abandon(project, run_dir, *extra):
    from bmad_loop import cli

    return cli.main(
        ["resolve", "--project", str(project.project), run_dir.name, "--abandon", *extra]
    )


def _branch_sha(project, branch) -> str:
    return git(project.project, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").strip()


def _registered_under(project, root: Path) -> list[Path]:
    resolved = root.resolve()
    return [
        p for p in verify.worktree_list(project.repo_root) if p.resolve().is_relative_to(resolved)
    ]


def _snapshot_untouched(project, replay_dir):
    """Everything an abandon refusal must leave as it was, for a later compare."""
    task = load_state(replay_dir).tasks["1-1-a"]
    return (
        _state_bytes(replay_dir),
        len(Journal(replay_dir).entries()),
        Path(task.worktree_path).is_dir(),
        _branch_sha(project, task.branch),
    )


def test_abandon_closes_an_escalated_replay_run_and_keeps_its_branch(
    project, tmp_path, monkeypatch, capsys
):
    """DW-535 happy path: the replay run escalated by the DW-534 done-row refusal is
    closed by `resolve <replay> --abandon --no-interactive`: its worktree is removed
    and unregistered, the branch stays at its commit, `replay-abandoned` is journaled
    and the run is finished with the pause cleared, the task still ESCALATED. The
    target, the board and the origin run are untouched. Afterwards `resume` refuses
    it as finished, `discover_runs` classifies it FINISHED, a second abandon refuses
    as not paused, and `delete` leaves no worktree registered under the run dir.

    Ablation: drop the `_verify_worktree_gone` call — this still passes (the teardown
    worked); see `test_abandon_refuses_when_the_teardown_leaves_the_worktree`."""
    from bmad_loop import cli

    engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    origin_before = _state_bytes(engine.run_dir)
    task = load_state(replay_dir).tasks["1-1-a"]
    unit, branch = Path(task.worktree_path), task.branch
    sha = _branch_sha(project, branch)
    src_before = (project.project / "src.txt").read_bytes()
    board_before = project.sprint_status.read_bytes()
    [escalated] = [e for e in Journal(replay_dir).entries() if e["kind"] == "story-escalated"]
    assert f"`bmad-loop resolve {replay_dir.name} --abandon`" in escalated["reason"]
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    out = capsys.readouterr().out
    assert f"kept on branch {branch}" in out
    assert not unit.exists() and _registered_under(project, unit.parent) == []
    assert _branch_sha(project, branch) == sha
    replay = load_state(replay_dir)
    assert replay.finished and not replay.paused and replay.paused_stage is None
    assert replay.paused_story_key is None
    a = replay.tasks["1-1-a"]
    assert a.phase == Phase.ESCALATED and a.branch == branch and a.worktree_path == str(unit)
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned"
    assert row["story_key"] == "1-1-a" and row["replay_of"] == engine.run_dir.name
    assert row["branch"] == branch and row["branch_kept"] is True
    assert row["worktree"] == str(unit)
    assert row["ref"] is None and "parked on" not in out  # nothing uncommitted
    assert (project.project / "src.txt").read_bytes() == src_before
    assert project.sprint_status.read_bytes() == board_before
    assert _state_bytes(engine.run_dir) == origin_before

    # closed for good: resume refuses, listings say finished, a re-abandon refuses
    capsys.readouterr()
    assert cli.main(["resume", "--project", str(project.project), replay_dir.name]) == 1
    assert "finished" in capsys.readouterr().err
    infos, _ = runs.discover_runs(project.project)
    [info] = [i for i in infos if i.run_id == replay_dir.name]
    assert info.status == runs.FINISHED
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    assert "is not paused at an escalation" in capsys.readouterr().err

    # delete leaves no registered worktree under the run dir; the branch survives
    runs.delete_run(project.project, replay_dir)
    assert not replay_dir.exists()
    assert _registered_under(project, replay_dir) == []
    assert _branch_sha(project, branch) == sha
    assert _state_bytes(engine.run_dir) == origin_before


def test_abandon_discards_the_preserved_integration_candidate(
    project, tmp_path, monkeypatch, capsys
):
    """DW-659: the target takes a conflicting commit while a replay of the kept unit
    waits, so the resume's candidate compose conflicts and escalates with the
    candidate preserved under the replay run's `candidates/`. `--abandon` discards
    that candidate before the teardown and closes the run: rc 0, `replay-abandoned`
    naming the candidate, the candidate off disk and unregistered, the branch kept.

    Ablation, performed: drop the `_discard_own_candidate` call in
    `abandon_replay_run` and abandon exits 1 at the under-run-dir guard."""
    engine, marker = _finished_kept_unit(project, tmp_path)

    def conflicting_target_commit():
        src = project.project / "src.txt"
        src.write_text(src.read_text() + "the operator's line\n")

    replay_dir = _mint_replay_then_resume(
        project, engine, marker, monkeypatch, conflicting_target_commit
    )
    replay = load_state(replay_dir)
    task = replay.tasks["1-1-a"]
    assert replay.paused_stage == PAUSE_ESCALATION and task.phase == Phase.ESCALATED
    cand = candidate_worktree_path(replay_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert "content conflict" in (replay.paused_reason or "")
    unit, branch = Path(task.worktree_path), task.branch
    sha = _branch_sha(project, branch)
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    monkeypatch.setattr(runs, "mux_sessions", lambda *, on_fault=None: [])
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0, capsys.readouterr().err

    assert not cand.exists() and not candidate_worktrees_dir(replay_dir).exists()
    assert _registered_under(project, replay_dir) == []
    assert not unit.exists() and _registered_under(project, unit.parent) == []
    assert _branch_sha(project, branch) == sha
    closed = load_state(replay_dir)
    assert closed.finished and not closed.paused
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["story_key"] == "1-1-a"
    assert row["candidate_worktree"] is not None
    assert Path(row["candidate_worktree"]).resolve() == cand


def test_abandon_discards_the_parked_candidate_pool(project, tmp_path, monkeypatch, capsys):
    """DW-660: a replay run that integrated before escalating may hold a parked
    candidate under `candidate-pool/`. `--abandon` discards it alongside the
    preserved candidate, so the under-run-dir guard passes and nothing stays
    registered under the run.

    Ablation: drop the `discard_candidate_pool` call in `abandon_replay_run` and
    abandon exits 1 at the under-run-dir guard."""
    from bmad_loop.workspace import (
        candidate_pool_dir,
        open_candidate_worktree,
        release_candidate_worktree,
    )

    engine, marker = _finished_kept_unit(project, tmp_path)

    def conflicting_target_commit():
        src = project.project / "src.txt"
        src.write_text(src.read_text() + "the operator's line\n")

    replay_dir = _mint_replay_then_resume(
        project, engine, marker, monkeypatch, conflicting_target_commit
    )
    head = rev_parse_head(project.project)
    parked = open_candidate_worktree(project.project, replay_dir, "0-0-earlier", head)
    release_candidate_worktree(project.project, parked, replay_dir)
    assert candidate_pool_dir(replay_dir).exists()
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    monkeypatch.setattr(runs, "mux_sessions", lambda *, on_fault=None: [])
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0, capsys.readouterr().err

    assert not candidate_pool_dir(replay_dir).exists()
    assert _registered_under(project, replay_dir) == []
    assert load_state(replay_dir).finished


@pytest.mark.parametrize("head", ["branch", "detached", "copied", "unpinned"])
def test_abandon_refuses_a_kept_unit_moved_into_the_candidate_path(
    project, tmp_path, monkeypatch, capsys, head
):
    """DW-659's discard is for a candidate only: with the recorded unit path gone,
    a tree at the run's candidate path is refused, not removed, and the run stays as
    it was — ``branch``: the kept unit moved there with its branch checked out;
    ``detached``: moved and detached at the inode the mint recorded; ``copied``:
    detached with the recorded inode made stale, as a copy-and-`git worktree
    repair` move would, so neither the branch nor the identity can tell it from a
    candidate; ``unpinned``: detached with no identity on record.

    Ablation (performed): drop the gone-unit-path refusal in `_discard_own_candidate`
    and ``detached``, ``copied`` and ``unpinned`` FAIL, the moved tree removed with
    its uncommitted notes (``branch`` FAILS on its message: the branch-checkout match
    still refuses it)."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    state = load_state(replay_dir)
    task = state.tasks["1-1-a"]
    unit = Path(task.worktree_path)
    if head == "copied":
        assert task.worktree_identity is not None
        task.worktree_identity = (task.worktree_identity[0], task.worktree_identity[1] + 1)
    elif head == "unpinned":
        task.worktree_identity = None
    save_state(replay_dir, state)
    moved = candidate_worktree_path(replay_dir, "1-1-a")
    moved.parent.mkdir()
    git(project.project, "worktree", "move", str(unit), str(moved))
    if head != "branch":
        git(moved, "checkout", "-q", "--detach")
    (moved / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(moved) in err and "may hold this unit" in err
    assert (moved / "extra-notes.txt").is_file()
    assert _state_bytes(replay_dir) == before
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())


@pytest.mark.parametrize("head", ["branch", "detached"])
def test_abandon_refuses_a_kept_unit_moved_into_the_candidate_pool(
    project, tmp_path, monkeypatch, capsys, head
):
    """DW-660's pool discard is for a parked candidate only: with the recorded unit
    path gone, a tree at the run's `candidate-pool/parked` is refused, not
    force-removed, and the moved unit keeps its uncommitted notes.

    Ablation (performed): call `discard_candidate_pool` directly in place of
    `_discard_parked_candidate` and both cases FAIL, the moved tree removed with
    its notes."""
    from bmad_loop.workspace import candidate_pool_path

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    moved = candidate_pool_path(replay_dir)
    moved.parent.mkdir()
    git(project.project, "worktree", "move", str(unit), str(moved))
    if head == "detached":
        git(moved, "checkout", "-q", "--detach")
    (moved / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(moved) in err and "may hold this unit" in err
    assert (moved / "extra-notes.txt").is_file()
    assert _state_bytes(replay_dir) == before
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())


def test_abandon_refuses_the_unit_branch_checked_out_at_the_candidate_path(
    project, tmp_path, monkeypatch, capsys
):
    """With the kept unit standing (detached), a worktree holding the unit's branch
    at the run's candidate path is not a candidate: abandon refuses, and the tree,
    its uncommitted notes and the unit are left as they were.

    Ablation (performed): drop the branch-checkout match in `_discard_own_candidate`
    and the tree at the candidate path is removed with its notes."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    task = load_state(replay_dir).tasks["1-1-a"]
    unit = Path(task.worktree_path)
    git(unit, "checkout", "-q", "--detach")
    cand = candidate_worktree_path(replay_dir, "1-1-a")
    cand.parent.mkdir()
    git(project.project, "worktree", "add", "-q", str(cand), task.branch)
    (cand / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(cand) in err and "has this unit's branch" in err
    assert (cand / "extra-notes.txt").is_file() and unit.is_dir()
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())


def test_abandon_keeps_the_candidate_when_the_unit_snapshot_fails(
    project, tmp_path, monkeypatch, capsys
):
    """The candidate is discarded only once the unit's own refusals and snapshot have
    passed: a failed snapshot ("nothing was abandoned") leaves it registered for
    inspection.

    Ablation, performed: move the `_discard_own_candidate` call back above the unit's
    preflight block and the candidate is gone after the refusal."""
    from bmad_loop import unitreplay

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    cand = candidate_worktree_path(replay_dir, "1-1-a")
    cand.parent.mkdir()
    git(project.project, "worktree", "add", "-q", "--detach", str(cand), "HEAD")

    def refuse(*_a, **_k):
        raise verify.GitError("snapshot refused")

    monkeypatch.setattr(unitreplay, "preserve_abandoned_unit", refuse)
    untouched = _snapshot_untouched(project, replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "nothing was abandoned" in capsys.readouterr().err
    assert cand.resolve() in [p.resolve() for p in worktree_list(project.project)]
    assert _snapshot_untouched(project, replay_dir) == untouched


def test_abandon_refuses_a_link_at_the_candidate_path(project, tmp_path, monkeypatch, capsys):
    """A link at the run's candidate path is not a candidate this run composed: git
    and the rmtree fallback would act on its target, so abandon refuses and the
    target and the unit are left as they were.

    Ablation, performed: drop the link refusal in `_discard_own_candidate` and the
    message assertion FAILS (the removal then fails on the link instead)."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the run's\n", encoding="utf-8")
    link = candidate_worktree_path(replay_dir, "1-1-a")
    link.parent.mkdir()
    link.symlink_to(outside, target_is_directory=True)
    untouched = _snapshot_untouched(project, replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "is a link, not a candidate" in capsys.readouterr().err
    assert (outside / "keep.txt").is_file()
    assert _snapshot_untouched(project, replay_dir) == untouched


def test_abandon_refuses_a_stray_worktree_under_the_run_before_any_teardown(
    project, tmp_path, monkeypatch, capsys
):
    """A worktree other than the unit and its candidate registered under the replay
    run dir refuses abandon BEFORE the unit worktree is torn down (DW-659: the guard
    used to run after it, leaving a paused run with no unit worktree).

    Ablation, performed: move the `_refuse_worktrees_left_under_run` call back after
    `_verify_worktree_gone` and the unit worktree is gone after the refusal."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    stray = replay_dir / "stray"
    git(project.project, "worktree", "add", "-q", "--detach", str(stray), "HEAD")
    untouched = _snapshot_untouched(project, replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert str(stray) in capsys.readouterr().err
    assert _snapshot_untouched(project, replay_dir) == untouched
    assert stray.is_dir()


def test_abandon_admits_cleared_escalation_pause(project, tmp_path, monkeypatch, capsys):
    """#958: a resume clears the pause before its engine starts, so an engine exit
    before run end leaves the replay run unpaused with its unit still ESCALATED.
    `--abandon` still closes it: rc 0, worktree removed, branch kept, run finished.

    Ablation, performed: restore the stage-only `paused_stage != PAUSE_ESCALATION`
    gate in `abandon_replay_run` and this reddens on rc."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    state = load_state(replay_dir)
    state.clear_pause()
    save_state(replay_dir, state)
    task = state.tasks["1-1-a"]
    unit, branch = Path(task.worktree_path), task.branch
    sha = _branch_sha(project, branch)
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0, capsys.readouterr().err

    assert f"kept on branch {branch}" in capsys.readouterr().out
    assert not unit.exists() and _registered_under(project, unit.parent) == []
    assert _branch_sha(project, branch) == sha
    replay = load_state(replay_dir)
    assert replay.finished and replay.paused_stage is None
    assert replay.tasks["1-1-a"].phase == Phase.ESCALATED
    assert Journal(replay_dir).entries()[-1]["kind"] == "replay-abandoned"


def test_abandon_parks_uncommitted_work_on_an_abandon_ref(project, tmp_path, monkeypatch, capsys):
    """An untracked file in the kept worktree is parked on
    `refs/attempt-preserve-dirty/<run>-<head8>-abandon` before the removal, named in
    the journal and on stdout, and the ref outlives `delete`.

    Ablation: replace the `preserve_abandoned_unit` call in `abandon_replay_run` with
    `ref = None` and the ref assertions fail (the file is lost with the worktree)."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    head = git(unit, "rev-parse", "HEAD").strip()
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    assert not unit.exists()
    assert git(project.project, "show", f"{ref}:extra-notes.txt") == "unsaved operator notes"
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["ref"] == ref
    assert ref in capsys.readouterr().out
    runs.delete_run(project.project, replay_dir)
    assert git(project.project, "rev-parse", "--verify", "-q", ref).strip()


def test_abandon_parks_the_kept_units_ignored_spec_and_board(
    project, tmp_path, monkeypatch, capsys
):
    """DW-537: abandon's own arguments to the shared capture are pinned, not just the
    capture. The kept worktree holds the run's spec and board as IGNORED files over a
    clean tracked tree — what `WorktreeFlow`'s seeds leave behind — so only the
    snapshot's `force_include` (`_orphan_owned_rels(wt, paths, spec_file)`) can park
    them, and the `-abandon` ref must carry both.

    Ablation: pass `None` for `task.spec_file` in `abandon_replay_run`'s
    `preserve_abandoned_unit` call and the spec rel drops from the ref (the board
    alone is forced in), failing the spec assertion."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    task = load_state(replay_dir).tasks["1-1-a"]
    unit = Path(task.worktree_path)
    spec_rel = task.spec_file
    board_rel = project.sprint_status.relative_to(project.project).as_posix()
    # On the unit branch the two are tracked; make them ignored files the clean
    # tracked tree no longer names, as in a real mount.
    gitignore = unit / ".gitignore"
    gitignore.write_text(
        gitignore.read_text(encoding="utf-8") + f"/{spec_rel}\n/{board_rel}\n", encoding="utf-8"
    )
    git(unit, "rm", "-q", "--cached", "--", spec_rel, board_rel)
    git(unit, "commit", "-q", "-am", "untrack the seeded artifacts")
    (unit / spec_rel).write_text("# the accepted spec, mount-only\n", encoding="utf-8")
    assert git(unit, "status", "--porcelain").strip() == ""
    assert (unit / board_rel).is_file()
    head = git(unit, "rev-parse", "HEAD").strip()
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    assert Journal(replay_dir).entries()[-1]["ref"] == ref
    parked = _ref_tree(project, ref)
    assert spec_rel in parked and board_rel in parked
    assert git(project.project, "show", f"{ref}:{spec_rel}") == "# the accepted spec, mount-only"


def test_delete_deregisters_a_paused_runs_kept_worktree(project, tmp_path, monkeypatch):
    """DW-538: deleting a paused (NOT abandoned) replay run that still holds its kept
    worktree under its own dir (the legacy moved shape) leaves no `.git/worktrees/<id>` admin entry behind — `delete_run` prunes
    against the run's code root after the rmtree, silently, when that worked.

    Ablation: drop the `_prune_deleted_run_worktrees` call from `delete_run` and
    `git worktree list` still names the unit path (as prunable)."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    replay = load_state(replay_dir)
    assert replay.paused and not replay.finished
    unit = Path(replay.tasks["1-1-a"].worktree_path)
    assert _registered_under(project, replay_dir) != []
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append)

    assert not replay_dir.exists()
    assert str(unit) not in git(project.project, "worktree", "list", "--porcelain")
    assert _registered_under(project, replay_dir) == []
    assert notes == []


def _record_launch_under(replay_dir, old_project: Path) -> None:
    """Re-spell the run's launch-time records as if the project had been renamed
    from ``old_project`` since: `project`, a project-owned `repo_root`, every task's
    `worktree_path`, and the absolute spec spellings a session reported in the tree
    it ran in. Lexical only — git's own registration stays on the live paths, the
    shape after a move plus `git worktree repair`."""
    state = load_state(replay_dir)
    live = Path(state.project)

    def moved(path: str) -> str:
        return str(old_project / Path(path).relative_to(live)) if path else path

    def moved_abs(path: str | None) -> str | None:
        if not path or not Path(path).is_absolute() or not Path(path).is_relative_to(live):
            return path
        return moved(path)

    state.project = str(old_project)
    state.repo_root = moved(state.repo_root)
    for task in state.tasks.values():
        task.worktree_path = moved(task.worktree_path) if task.worktree_path else None
        task.spec_file = moved_abs(task.spec_file)
        task.dispatched_spec_file = moved_abs(task.dispatched_spec_file)
        for record in task.sessions:
            if record.result_json is not None:
                spec = record.result_json.get("spec_file")
                if isinstance(spec, str):
                    record.result_json["spec_file"] = moved_abs(spec)
    save_state(replay_dir, state)


def test_delete_prunes_against_the_moved_projects_code_root(project, tmp_path, monkeypatch):
    """After a project rename the persisted `code_root` names the launch-time tree,
    which no longer exists; `delete_run` prunes the live repository instead, so the
    kept unit is deregistered and nothing is warned.

    Ablation: prune `state.code_root` unrebased and the unit stays registered, with a
    warning aimed at the gone path."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    _record_launch_under(replay_dir, tmp_path / "renamed-away")
    assert _registered_under(project, replay_dir) != []
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append)

    assert not replay_dir.exists()
    assert _registered_under(project, replay_dir) == []
    assert notes == []


def test_delete_warns_when_a_kept_worktree_stays_registered(project, tmp_path, monkeypatch):
    """DW-538's degrade is visible: `verify.worktree_prune` never raises, so a prune
    that cleared nothing surfaces through `warn` from the re-list — and the run is
    still deleted (the rmtree already happened).

    Ablation: have `_prune_deleted_run_worktrees` return `None` after its re-list
    and `notes == []`, failing the unpack."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    monkeypatch.setattr(verify, "worktree_prune", lambda _repo: None)
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append)

    assert not replay_dir.exists()
    [note] = notes
    assert f"run {replay_dir.name} deleted" in note
    assert str(unit) in note and "git worktree prune" in note


def test_delete_warns_when_the_run_state_is_missing(project, tmp_path, monkeypatch):
    """A missing state.json leaves the code root unknown: `delete_run` still prunes
    `project` (the usual root, so the unit is deregistered here), but a clean
    listing there is not reported as a confirmed cleanup — the run might have
    recorded a `repo_root` override. (A present but unreadable state.json is
    refused before any removal, since it might hold sweep ledger closes;
    `test_delete_run_refuses_a_run_it_cannot_check_for_held_closes` pins that.)

    Ablation: make the state-is-None arm return `_prune_deleted_run_worktrees`'s
    result alone and `notes == []`, failing the unpack."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    (replay_dir / "state.json").unlink()
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append, force=True)

    assert not replay_dir.exists()
    assert _registered_under(project, replay_dir) == []
    [note] = notes
    assert "run state was missing or unreadable" in note and "git worktree prune" in note


def test_delete_warns_when_the_worktree_listing_fails(project, tmp_path, monkeypatch):
    """The other DW-538 degrade: a re-list git cannot answer is not "nothing left
    registered" — `warn` says so, and the delete still completes (run dir and its
    control plane both gone).

    Ablation: return `None` from the `except verify.GitError` branch of
    `_prune_deleted_run_worktrees` and `notes == []`, failing the unpack."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)

    def _unlistable(_repo):
        raise verify.GitError("git worktree list: simulated fault")

    monkeypatch.setattr(verify, "worktree_list", _unlistable)
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append)

    assert not replay_dir.exists()
    assert replay_dir.name not in {i.run_id for i in runs.discover_runs(project.project)[0]}
    [note] = notes
    assert "cannot list the git worktrees" in note and "simulated fault" in note
    assert "git worktree prune" in note


def test_delete_deregisters_a_kept_worktree_whose_directory_is_gone(project, tmp_path, monkeypatch):
    """The run's `worktrees/` was removed by hand, leaving git's admin entry: the
    recorded mount still sends `delete_run` to prune, so no stale registration
    outlives the run.

    Ablation: key `held_worktrees` on `os.path.lexists(run_dir / "worktrees")` alone
    and the unit stays registered."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    shutil.rmtree(replay_dir / "worktrees")
    assert _registered_under(project, replay_dir) != []
    notes: list[str] = []

    runs.delete_run(project.project, replay_dir, warn=notes.append)

    assert not replay_dir.exists()
    assert _registered_under(project, replay_dir) == []
    assert notes == []


def test_abandon_refuses_a_run_that_is_not_a_replay(project, tmp_path, monkeypatch, capsys):
    """An ordinary run paused at an escalation has re-arm and adopt; abandon refuses
    it, naming replay runs and both gestures, and changes nothing.

    Ablation: drop the `not state.replay_of` check in `unitreplay.abandon_refusal`
    and the message assertion fails."""
    engine, _ = _deferred_unit_then_escalation(project, tmp_path)
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    before = _state_bytes(engine.run_dir)
    rows = len(Journal(engine.run_dir).entries())

    assert _abandon(project, engine.run_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert "closes replay runs only" in err
    assert f"bmad-loop resolve {engine.run_dir.name}`" in err and "--adopt-branch" in err
    assert _state_bytes(engine.run_dir) == before
    assert len(Journal(engine.run_dir).entries()) == rows
    assert Path(engine.state.tasks["1-1-a"].worktree_path).is_dir()


def test_abandon_refuses_an_isolated_sweep_run_holding_its_close(
    project_v7_store_repo, monkeypatch, capsys
):
    """DW-571. An isolated T3 sweep run paused at an escalation, with its close of
    DW-1 still `done` in the shared ledger, cannot be abandoned: a sweep run is
    never a replay, so `resolve --abandon` refuses it with "closes replay runs
    only". The state, the journal and the ledger stay byte-identical, and DW-1
    stays `done`.

    Ablation: drop the `not state.replay_of` check in
    `unitreplay.abandon_refusal` and the message assertion fails."""
    import test_sweep as ts

    engine, paths, _store, _rel, task = ts._held_sweep_run(project_v7_store_repo)
    task.phase = Phase.ESCALATED
    engine.state.paused_stage = PAUSE_ESCALATION
    engine._save()
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    assert runs.held_sweep_closes(paths.project, engine.run_dir) == ["DW-1"]  # premise
    before = _state_bytes(engine.run_dir)
    rows = len(Journal(engine.run_dir).entries())
    ledger_before = paths.deferred_work.read_bytes()

    assert _abandon_at(paths.project, engine.run_dir) == 1

    assert "closes replay runs only" in capsys.readouterr().err
    assert _state_bytes(engine.run_dir) == before
    assert len(Journal(engine.run_dir).entries()) == rows
    assert paths.deferred_work.read_bytes() == ledger_before
    assert not ts.ledger_entries(paths)["DW-1"].open


def _abandon_at(project_root: Path, run_dir: Path) -> int:
    from bmad_loop import cli

    return cli.main(
        ["resolve", "--project", str(project_root), run_dir.name, "--abandon", "--no-interactive"]
    )


def test_abandon_refuses_a_finished_run(project, tmp_path, monkeypatch, capsys):
    """A finished run is not paused at an escalation: the existing message, rc 1."""
    engine, _marker = _finished_kept_unit(project, tmp_path)
    monkeypatch.setattr(runs, "engine_liveness", lambda _run_dir: "dead")
    before = _state_bytes(engine.run_dir)

    assert _abandon(project, engine.run_dir, "--no-interactive") == 1

    assert "is not paused at an escalation (stage: none)" in capsys.readouterr().err
    assert _state_bytes(engine.run_dir) == before
    assert Path(engine.state.tasks["1-1-a"].worktree_path).is_dir()


def test_abandon_leaves_everything_when_the_snapshot_fails(project, tmp_path, monkeypatch, capsys):
    """A snapshot failure raises before the teardown: rc 1, the error printed, and
    the worktree, branch, state and journal untouched."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    (unit / "extra-notes.txt").write_text("unsaved\n", encoding="utf-8")
    before = _snapshot_untouched(project, replay_dir)

    def boom(*_a, **_k):
        raise verify.GitError("snapshot refused (test fault)")

    monkeypatch.setattr(verify, "snapshot_worktree", boom)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "snapshot refused (test fault)" in capsys.readouterr().err
    assert _snapshot_untouched(project, replay_dir) == before
    assert (unit / "extra-notes.txt").is_file()


def test_abandon_discard_journals_what_the_teardown_degrades(project, tmp_path, monkeypatch):
    """`abandon_replay_run` wires `discard_worktree`'s teardown callback to the
    replay run's journal, so a destroyed worktree-private submodule clone is recorded.

    Ablation (performed): drop `on_teardown_degraded=` from abandon's
    `discard_worktree` call and this FAILS."""
    from bmad_loop import unitreplay
    from bmad_loop.workspace import discard_worktree as real_discard

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)

    def discard(*args, on_teardown_degraded=None, **kwargs):
        assert on_teardown_degraded is not None, "abandon passed no teardown callback"
        on_teardown_degraded("probe line")
        real_discard(*args, **kwargs)

    monkeypatch.setattr(unitreplay, "discard_worktree", discard)

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    rows = [e for e in Journal(replay_dir).entries() if e["kind"] == "worktree-teardown-degraded"]
    assert [(r["story_key"], r["error"]) for r in rows] == [("1-1-a", "probe line")]


@pytest.mark.parametrize("leftover", ["on-disk", "registered"])
def test_abandon_refuses_when_the_teardown_leaves_the_worktree(
    project, tmp_path, monkeypatch, capsys, leftover
):
    """`discard_worktree` is best effort: when the worktree is still on disk, or its
    dir is gone but git still lists it, abandon raises naming the path and records
    nothing — the run stays paused, the task and journal unchanged.

    Ablation: drop the `_verify_worktree_gone` call in `abandon_replay_run` and the
    run is recorded finished over the surviving worktree."""
    from bmad_loop import unitreplay

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    state_before = _state_bytes(replay_dir)
    rows = len(Journal(replay_dir).entries())

    def partial(_repo, path, _branch, *, run_dir, root=None, on_teardown_degraded=None):
        if leftover == "registered":
            shutil.rmtree(path)  # the dir goes, git's admin entry stays

    monkeypatch.setattr(unitreplay, "discard_worktree", partial)
    monkeypatch.setattr(verify, "worktree_prune", lambda _repo: None)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(unit) in err
    assert ("still on disk" if leftover == "on-disk" else "still registered") in err
    assert _state_bytes(replay_dir) == state_before
    assert len(Journal(replay_dir).entries()) == rows


@pytest.mark.parametrize("removal", ["git-remove", "rmtree"])
@pytest.mark.parametrize("branch_gone", [False, True], ids=["branch-kept", "branch-gone"])
def test_abandon_completes_when_the_worktree_is_already_gone(
    project, tmp_path, monkeypatch, capsys, removal, branch_gone
):
    """An earlier abandon crashed after the teardown and before the save: the
    worktree is gone and the run still paused. Re-running abandon skips straight to
    the journal and state write, recording the `worktree` path. `rmtree` leaves git's
    admin entry behind, which the already-gone arm prunes before its listing check.
    With the unit branch deleted too, abandon still closes the run and says the
    branch no longer exists (`branch_kept` false).

    Ablation: drop the else-arm `verify.worktree_prune` in `abandon_replay_run` and
    the `rmtree` rows fail ("still registered")."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    task = load_state(replay_dir).tasks["1-1-a"]
    unit = Path(task.worktree_path)
    if removal == "git-remove":
        git(project.project, "worktree", "remove", "--force", str(unit))
    else:
        shutil.rmtree(unit)
        assert _registered_under(project, unit.parent)  # the admin entry survives
    if branch_gone:
        # update-ref, not `branch -D`: a stale admin entry still "has it checked out"
        git(project.project, "update-ref", "-d", f"refs/heads/{task.branch}")
    assert not unit.exists()
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    replay = load_state(replay_dir)
    assert replay.finished and not replay.paused
    assert _registered_under(project, unit.parent) == []
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["worktree"] == str(unit)
    assert row["ref"] is None and row["branch_kept"] is (not branch_gone)
    out = capsys.readouterr().out
    if branch_gone:
        assert f"branch {task.branch} of 1-1-a no longer exists" in out
    else:
        assert f"kept on branch {task.branch}" in out


def test_abandon_rebases_the_kept_worktree_of_a_moved_project(
    project, tmp_path, monkeypatch, capsys
):
    """After a project rename the recorded `worktree_path` names the launch-time
    tree. Abandon rebases it onto the live project, so the standing worktree is
    snapshotted and removed — not taken for already gone, closed unsnapshotted and
    its uncommitted work left for `delete` to destroy.

    Ablation: use `Path(task.worktree_path)` unrebased in `abandon_replay_run` and the
    worktree survives the abandon with no ref parked."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    head = git(unit, "rev-parse", "HEAD").strip()
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    _record_launch_under(replay_dir, tmp_path / "renamed-away")
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    assert not unit.exists() and _registered_under(project, unit.parent) == []
    assert git(project.project, "show", f"{ref}:extra-notes.txt") == "unsaved operator notes"
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["ref"] == ref
    assert row["worktree"] == str(unit)


def test_abandon_retry_recovers_the_snapshot_an_earlier_attempt_parked(
    project, tmp_path, monkeypatch, capsys
):
    """The first abandon parks uncommitted work and removes the worktree, then fails
    its gone-check (a transient listing fault): the run stays paused. The retry takes
    the already-gone arm, and must still journal and print the parked ref — not
    record a clean abandon over preserved work.

    Ablation: drop the `_earlier_abandon_ref` call in `abandon_replay_run` and the
    retry journals `ref: None`."""
    from bmad_loop import unitreplay

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    head = git(unit, "rev-parse", "HEAD").strip()
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    real_gone = unitreplay._verify_worktree_gone

    def flaky_gone(repo_root, wt):
        monkeypatch.setattr(unitreplay, "_verify_worktree_gone", real_gone)
        raise unitreplay.AbandonError("cannot list the worktrees (simulated fault)")

    monkeypatch.setattr(unitreplay, "_verify_worktree_gone", flaky_gone)
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    assert not unit.exists() and not load_state(replay_dir).finished
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["ref"] == ref
    assert ref in capsys.readouterr().out
    assert load_state(replay_dir).finished


def test_abandon_retry_reports_a_snapshot_pruned_since_the_earlier_attempt(
    project, tmp_path, monkeypatch, capsys
):
    """As the recovery retry above, but the parked ref is pruned between the attempts
    (another run's `scm.preserve_keep` retention): the retry still closes the run —
    the ref cannot come back — but journals `ref_pruned` and warns that the work is
    gone, rather than telling the operator it is parked on a ref that does not exist.

    Ablation: drop the `ref_exists_checked` line in `abandon_replay_run` and the row
    reads `ref_pruned: False` with "is parked on" printed."""
    from bmad_loop import unitreplay

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    head = git(unit, "rev-parse", "HEAD").strip()
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    real_gone = unitreplay._verify_worktree_gone

    def flaky_gone(repo_root, wt):
        monkeypatch.setattr(unitreplay, "_verify_worktree_gone", real_gone)
        raise unitreplay.AbandonError("cannot list the worktrees (simulated fault)")

    monkeypatch.setattr(unitreplay, "_verify_worktree_gone", flaky_gone)
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    git(project.project, "update-ref", "-d", ref)
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["ref"] == ref
    assert row["ref_pruned"] is True
    captured = capsys.readouterr()
    assert "is parked on" not in captured.out
    assert ref in captured.err and "has since been pruned" in captured.err
    assert load_state(replay_dir).finished


def test_abandon_retry_reports_the_newest_serialized_snapshot(
    project, tmp_path, monkeypatch, capsys
):
    """Three attempts over one dirty HEAD: the first parks `-abandon` and its teardown
    leaves the worktree on disk; the second parks `-abandon-r2` (the serial probe), then
    removes the worktree and fails its gone-check; the third takes the already-gone arm
    and must report `-r2`, the newest snapshot — read from the `replay-abandon-snapshot`
    rows journaled before each teardown, not guessed from ref names.

    Ablation: match `_earlier_abandon_ref` on the unsuffixed ref name (the pre-fix
    shape) and the third attempt reports the older `-abandon` ref."""
    from bmad_loop import unitreplay

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    head = git(unit, "rev-parse", "HEAD").strip()
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    real_discard, real_gone = unitreplay.discard_worktree, unitreplay._verify_worktree_gone

    monkeypatch.setattr(unitreplay, "discard_worktree", lambda *_a, **_k: None)
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    assert unit.is_dir()
    (unit / "extra-notes.txt").write_text("later operator notes\n", encoding="utf-8")

    def flaky_gone(repo_root, wt):
        monkeypatch.setattr(unitreplay, "_verify_worktree_gone", real_gone)
        raise unitreplay.AbandonError("cannot list the worktrees (simulated fault)")

    monkeypatch.setattr(unitreplay, "discard_worktree", real_discard)
    monkeypatch.setattr(unitreplay, "_verify_worktree_gone", flaky_gone)
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    assert not unit.exists() and not load_state(replay_dir).finished
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    base = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    snaps = [
        e["ref"] for e in Journal(replay_dir).entries() if e["kind"] == "replay-abandon-snapshot"
    ]
    assert snaps == [base, f"{base}-r2"]
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["ref"] == f"{base}-r2"
    assert git(project.project, "show", f"{base}-r2:extra-notes.txt") == "later operator notes"
    assert f"{base}-r2" in capsys.readouterr().out


@pytest.mark.parametrize("on_branch", [False, True], ids=["new-commit", "branch-ancestor"])
def test_abandon_parks_commits_on_a_detached_head(
    project, tmp_path, monkeypatch, capsys, on_branch
):
    """A clean kept worktree on a detached HEAD: a commit the unit branch lacks is
    reachable only from that HEAD, which goes with the worktree, so abandon points the
    `-abandon` ref at it and the commit outlives `delete`. A detached HEAD the branch
    already contains needs no ref.

    The ref holds a fresh commit of the HEAD tree parented on HEAD, not HEAD itself:
    retention ranks refs by committer date, and the detached commit here is dated
    2001, so a ref pointed straight at it would be pruned first.

    Ablation: drop the detached-HEAD arm of `preserve_abandoned_unit` and the
    new-commit row journals `ref: None`; point the ref at HEAD itself and the
    committer-date assertion fails."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    git(unit, "checkout", "-q", "--detach")
    if not on_branch:
        (unit / "detached-work.txt").write_text("committed off-branch\n", encoding="utf-8")
        git(unit, "add", "detached-work.txt")
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z")
        git(unit, "commit", "-q", "-m", "detached work")
        monkeypatch.delenv("GIT_COMMITTER_DATE")
    head = git(unit, "rev-parse", "HEAD").strip()
    assert git(unit, "status", "--porcelain", "--untracked-files=all") == ""
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0

    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and not unit.exists()
    if on_branch:
        assert row["ref"] is None
        return
    ref = f"refs/attempt-preserve-dirty/{replay_dir.name}-{head[:8]}-abandon"
    assert row["ref"] == ref and ref in capsys.readouterr().out
    runs.delete_run(project.project, replay_dir)
    assert git(project.project, "rev-parse", f"{ref}^").strip() == head
    assert git(project.project, "rev-parse", f"{ref}^{{tree}}") == git(
        project.project, "rev-parse", f"{head}^{{tree}}"
    )
    assert int(git(project.project, "log", "-1", "--format=%ct", ref)) > 978307200


def test_abandon_refuses_when_the_worktree_registration_is_lost(
    project, tmp_path, monkeypatch, capsys
):
    """The kept worktree reads registered at abandon's own check, then not at
    `preserve_abandoned_unit`'s (a transient `git worktree list` refusal reads as
    unregistered): abandon refuses with the run still paused and the dirty worktree
    on disk, rather than reading "unregistered" as "nothing to park" and handing the
    tree to the teardown's rmtree fallback.

    Ablation: return `None` from the guard in `preserve_abandoned_unit` (the pre-fix
    shape) and the abandon succeeds with the worktree and its notes deleted."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    (unit / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    real = verify.worktree_is_registered
    answers = iter([True])

    def flickering(repo, path):
        return next(answers, False) and real(repo, path)

    monkeypatch.setattr(verify, "worktree_is_registered", flickering)
    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "cannot be preserved" in capsys.readouterr().err
    assert (unit / "extra-notes.txt").read_text(encoding="utf-8") == "unsaved operator notes\n"
    assert not load_state(replay_dir).finished
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())


def test_abandon_refuses_when_the_branch_check_cannot_answer(
    project, tmp_path, monkeypatch, capsys
):
    """A branch-existence check that faults is not "the branch is gone": abandon
    raises with the run still paused and no `replay-abandoned` row, and a retry once
    the refs read again records `branch_kept` true.

    Ablation: call the folding `verify.branch_exists` instead and the fault is
    journaled as `branch_kept: false` with the run finished."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    real = verify.branch_exists_checked

    def faulty(_repo, _name):
        raise verify.GitError("git for-each-ref failed (simulated fault)")

    monkeypatch.setattr(verify, "branch_exists_checked", faulty)
    assert _abandon(project, replay_dir, "--no-interactive") == 1
    assert "simulated fault" in capsys.readouterr().err
    assert not load_state(replay_dir).finished
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())

    monkeypatch.setattr(verify, "branch_exists_checked", real)
    assert _abandon(project, replay_dir, "--no-interactive") == 0
    assert Journal(replay_dir).entries()[-1]["branch_kept"] is True


def _bump_generation_then_confirm(replay_dir):
    def confirm(_question):
        state = load_state(replay_dir)
        state.tasks["1-1-a"].generation += 1
        save_state(replay_dir, state)
        return True

    return confirm


def test_abandon_locked_recheck_refuses_a_changed_escalation(
    project, tmp_path, monkeypatch, capsys
):
    """The escalation changes between resolve's lock-free checks and the lock (the
    task's generation moved while the prompt was open): abandon refuses and leaves
    the worktree, branch and journal as they were.

    Ablation: drop the `fresh_task.generation != task.generation` check in
    `cli._resolve_abandon` and the run is abandoned (rc 0)."""
    from bmad_loop import cli

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    before = _snapshot_untouched(project, replay_dir)
    monkeypatch.setattr(cli, "_confirm", _bump_generation_then_confirm(replay_dir))

    assert _abandon(project, replay_dir) == 1

    assert "changed while resolve was in progress" in capsys.readouterr().err
    assert _snapshot_untouched(project, replay_dir)[1:] == before[1:]
    assert not load_state(replay_dir).finished


def test_abandon_locked_recheck_refuses_an_engine_live_under_the_lock(
    project, tmp_path, monkeypatch, capsys
):
    """Liveness reads dead at `cmd_resolve`'s gate but alive by the locked re-check:
    abandon refuses "still live" and changes nothing.

    Ablation: drop the `fresh_live == "alive"` refusal in `cli._resolve_abandon` and
    the run is abandoned (rc 0)."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    before = _snapshot_untouched(project, replay_dir)
    calls = []

    def liveness(_run_dir):
        calls.append(_run_dir)
        return "dead" if len(calls) == 1 else "alive"

    monkeypatch.setattr(runs, "engine_liveness", liveness)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "is still live" in capsys.readouterr().err
    assert len(calls) == 2
    assert _snapshot_untouched(project, replay_dir) == before


def test_abandon_declined_prompt_changes_nothing(project, tmp_path, monkeypatch, capsys):
    """Without `--no-interactive` abandon confirms; a declined prompt leaves the run
    paused at the escalation, worktree and branch in place."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    before = _snapshot_untouched(project, replay_dir)
    monkeypatch.setattr("builtins.input", lambda _q="": "n")
    capsys.readouterr()

    assert _abandon(project, replay_dir) == 0

    captured = capsys.readouterr()
    assert "cancelled — run is still paused at the escalation" in captured.out
    assert "is kept" in captured.err  # the warning named what survives
    assert _snapshot_untouched(project, replay_dir) == before


@pytest.mark.parametrize("flag", ["--resume", "--no-resume"])
def test_abandon_with_a_resume_flag_is_a_usage_error(project, tmp_path, monkeypatch, capsys, flag):
    """Abandon never resumes, so either resume answer with it is a usage error,
    refused before anything changes."""
    from bmad_loop.cli import ExitCode

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    before = _snapshot_untouched(project, replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive", flag) == ExitCode.USAGE

    assert "nothing to resume" in capsys.readouterr().err
    assert _snapshot_untouched(project, replay_dir) == before


def test_abandon_refuses_a_plain_directory_at_the_worktree_path(
    project, tmp_path, monkeypatch, capsys
):
    """A plain directory where the kept worktree was registered cannot be snapshotted
    (git inside it would address the project checkout), and the teardown's rmtree
    fallback would delete it unsaved: abandon refuses and leaves it standing.

    Ablation: drop the `not registered` refusal in `abandon_replay_run` and the
    directory is deleted and the run recorded finished."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    git(project.project, "worktree", "remove", "--force", str(unit))
    unit.mkdir()
    (unit / "copied-by-hand.txt").write_text("operator copy\n", encoding="utf-8")
    state_before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "is not a registered git worktree" in capsys.readouterr().err
    assert (unit / "copied-by-hand.txt").is_file()
    assert _state_bytes(replay_dir) == state_before


def test_abandon_refuses_another_worktree_registered_at_the_kept_path(
    project, tmp_path, monkeypatch, capsys
):
    """The kept unit was moved away and another linked worktree registered at its
    recorded path: registered, under the run's worktrees dir, yet not the directory
    minted there. Abandon refuses rather than snapshot and remove that unrelated
    worktree, and leaves both trees and the run as they were.

    Ablation: drop the `worktree_identity` compare in `_foreign_worktree_refusal` and
    the other worktree is removed and the run recorded finished."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    # Moved, not removed: the original tree keeps its inode, so the new one cannot
    # reuse it.
    git(project.project, "worktree", "move", str(unit), str(tmp_path / "moved-unit"))
    git(project.project, "worktree", "add", "--detach", str(unit), "HEAD")
    (unit / "other-work.txt").write_text("someone else's work\n", encoding="utf-8")
    before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "no longer holds the directory this run minted" in capsys.readouterr().err
    assert (unit / "other-work.txt").is_file()
    assert (tmp_path / "moved-unit").is_dir()
    assert _state_bytes(replay_dir) == before


def test_abandon_refuses_a_recorded_worktree_outside_the_runs_worktrees(
    project, tmp_path, monkeypatch, capsys
):
    """A recorded `worktree_path` naming a linked worktree outside both the run's own
    worktrees dir and a lender's — with an identity record that matches it — is
    refused on placement alone: abandon removes only a unit this run mounted.

    Ablation: drop the placement check in `_foreign_worktree_refusal` and the
    outside worktree is removed."""
    from bmad_loop.platform_util import root_identity_record

    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    git(project.project, "worktree", "add", "--detach", str(elsewhere), "HEAD")
    state = load_state(replay_dir)
    state.tasks["1-1-a"].worktree_path = str(elsewhere)
    state.tasks["1-1-a"].worktree_identity = root_identity_record(elsewhere)
    save_state(replay_dir, state)
    before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "is neither under run" in capsys.readouterr().err
    assert elsewhere.is_dir()
    assert _state_bytes(replay_dir) == before


def test_abandon_tears_down_a_leased_mount(project, tmp_path, monkeypatch, capsys):
    """An in-place replay run's tree lives in the origin that lends it. Abandon
    admits it through the lease, removes it there — with `git worktree remove`
    failing, the rmtree fallback is confined to the lender's ``worktrees/`` — and
    journals as for any abandon. The replay run finishing releases the lease; the
    lease file stays as an inert record.

    Ablations (performed): drop the lease arm of `_foreign_worktree_refusal`'s
    placement check (abandon refuses the tree as foreign); drop ``root=`` from the
    abandon's `discard_worktree` call (the rmtree is refused, the tree survives,
    "still on disk"). Each FAILS this."""
    engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    assert unit.parent == engine.run_dir / "worktrees"
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]
    _always_fail_worktree_remove(monkeypatch)
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0, capsys.readouterr().err

    assert not unit.exists() and _registered_under(project, engine.run_dir) == []
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["worktree"] == str(unit)
    assert load_state(replay_dir).finished
    assert not runs.lease_held(engine.run_dir)
    assert (engine.run_dir / runs.MOUNT_LEASES_DIR / replay_dir.name).is_file()


def test_abandon_refuses_a_mount_in_a_run_that_lends_it_no_lease(
    project, tmp_path, monkeypatch, capsys
):
    """A tree in another run's ``worktrees/`` is this replay run's to tear down only
    while that run holds this run's lease: without it, abandon refuses on
    placement and changes nothing.

    Ablation (performed): accept any sibling run's ``worktrees/`` in
    `_leased_mount_root` (skip the lease file check) — the tree is removed and
    this FAILS."""
    engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    (engine.run_dir / runs.MOUNT_LEASES_DIR / replay_dir.name).unlink()
    before = _snapshot_untouched(project, replay_dir)
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    assert "is neither under run" in capsys.readouterr().err
    assert _snapshot_untouched(project, replay_dir) == before


def test_abandon_closes_a_legacy_moved_replay(project, tmp_path, monkeypatch, capsys):
    """A replay run an older binary minted holds its tree under its own
    ``worktrees/`` (moved there with `git worktree move`): abandon still admits
    and removes it, and closes the run."""
    _engine, replay_dir = _legacy_escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    assert unit.parent == replay_dir / "worktrees"
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 0, capsys.readouterr().err

    assert not unit.exists() and _registered_under(project, replay_dir) == []
    row = Journal(replay_dir).entries()[-1]
    assert row["kind"] == "replay-abandoned" and row["worktree"] == str(unit)
    assert load_state(replay_dir).finished


def test_abandon_refuses_while_the_moved_kept_unit_is_registered_under_the_run(
    project, tmp_path, monkeypatch, capsys
):
    """The operator moved the kept unit with `git worktree move` to another path under
    the replay run's directory: its recorded path is gone, which reads as already
    torn down, but the tree still holds uncommitted work that a later `delete` would
    rmtree. Abandon refuses while a worktree is registered under the run, and leaves
    the tree and the run as they were.

    Ablation: drop the `_refuse_worktrees_left_under_run` call in
    `abandon_replay_run` and the run is recorded finished with no snapshot."""
    _engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    moved = replay_dir / "moved-by-hand"
    git(project.project, "worktree", "move", str(unit), str(moved))
    (moved / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    before = _state_bytes(replay_dir)

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(moved) in err and "git worktree move" in err
    assert (moved / "extra-notes.txt").is_file()
    assert _state_bytes(replay_dir) == before
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())


@pytest.mark.parametrize("head", ["branch", "detached"])
def test_abandon_refuses_while_the_kept_unit_is_moved_within_its_lender(
    project, tmp_path, monkeypatch, capsys, head
):
    """An in-place replay's tree, moved by hand to another path under the lender's
    ``worktrees/``: the recorded path is gone, which reads as already torn down,
    but finishing would release the lease and leave the moved tree — uncommitted
    work and all — to the lender's next reclaim. Abandon refuses while a worktree
    under the lender holds this unit: its branch checked out, or (detached) the
    inode the mint recorded. The tree, the run and the lease stay as they were.

    Ablations (performed): drop the `_refuse_unit_left_in_lender` call (both cases
    FAIL, the run recorded finished with no snapshot); drop its inode match (the
    ``detached`` case FAILS)."""
    engine, replay_dir = _escalated_replay(project, tmp_path, monkeypatch)
    unit = Path(load_state(replay_dir).tasks["1-1-a"].worktree_path)
    assert unit.parent == engine.run_dir / "worktrees"
    moved = unit.parent / "moved-by-hand"
    git(project.project, "worktree", "move", str(unit), str(moved))
    if head == "detached":
        git(moved, "checkout", "-q", "--detach")
    (moved / "extra-notes.txt").write_text("unsaved operator notes\n", encoding="utf-8")
    before = _state_bytes(replay_dir)
    capsys.readouterr()

    assert _abandon(project, replay_dir, "--no-interactive") == 1

    err = capsys.readouterr().err
    assert str(moved) in err and "git worktree move" in err
    assert (moved / "extra-notes.txt").is_file()
    assert _state_bytes(replay_dir) == before
    assert all(e["kind"] != "replay-abandoned" for e in Journal(replay_dir).entries())
    assert runs.lease_borrowers(engine.run_dir) == [replay_dir.name]


# --------------------------------------------- tickets: the dirty-initiative gate
#
# A tickets unit's commit stages the whole checkout, so a person's uncommitted edit
# under the initiative folder would ride it; the gate pauses before the unit opens.
# The run's own ledger writes there never trip it. Helpers from
# tests/test_tickets_engine.py (FakeTicketTree; no real `tickets.py` spawn).


def _mount_aware(engine, tree, main):
    """Each unit mount reads the fake through its own tree (`_MountTree`), as
    `tickets.py --project-root <mount>` would; the main checkout reads it as is."""
    from test_tickets_engine import _MountTree

    engine._ticket_tree_factory = lambda root, pin, folder=None: (
        tree if root == main else _MountTree(tree, main, root)
    )
    return engine


def _tickets_worktree_engine(layout, tree, plan):
    from test_tickets_engine import _builds, _policy, make_engine

    pol = replace(_policy(), scm=ScmPolicy(isolation="worktree", delete_branch=False))
    engine, adapter = make_engine(layout, tree, policy=pol, script=[_builds(layout, tree, plan)])
    return _mount_aware(engine, tree, layout.project), adapter


def test_dirty_initiative_pauses_before_unit_open(project_v7):
    """An uncommitted file under the initiative folder that the run does not own
    pauses the run at `ticket-tree` before the ticket's unit opens — no task, no
    session, no worktree or unit branch — and the reason names the path. Once
    the edit is committed, the resume re-picks the ticket and builds it.
    Ablation (performed): drop the `_gate_dirty_initiative` call from
    `_dispatch_ref` and the unit opens and builds — this FAILS."""
    from conftest import ticket_row
    from test_tickets_engine import _builds, _resumed, _tree

    from bmad_loop.model import PAUSE_TICKET_TREE

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    engine, adapter = _tickets_worktree_engine(project_v7, tree, plan)
    note = project_v7.initiative_folder / "operator-notes.md"
    note.write_bytes(b"draft the cart rules\n")
    rel = note.relative_to(project_v7.project).as_posix()

    assert engine.run().paused

    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_TICKET_TREE, "1.1")
    assert rel in (state.paused_reason or "")
    assert state.tasks == {} and adapter.sessions == []
    assert git(project_v7.project, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert git(project_v7.project, "branch", "--list", "bmad-loop/*").strip() == ""
    halts = [e for e in engine.journal.entries() if e.get("kind") == "ticket-pick-halt"]
    assert [(e["ref"], e["cause"], e["stage"]) for e in halts] == [
        ("1.1", "dirty-initiative", PAUSE_TICKET_TREE)
    ]

    git(project_v7.project, "add", rel)
    git(project_v7.project, "commit", "-q", "-m", "operator notes")
    resumed, adapter = _resumed(engine, tree, [_builds(project_v7, tree, plan)])
    _mount_aware(resumed, tree, project_v7.project).run()

    assert load_state(engine.run_dir).tasks["1.1"].phase == Phase.DONE
    assert len(adapter.sessions) == 1


def test_dirty_ledger_only_does_not_pause(project_v7):
    """The deferred-work ledger lives in the initiative folder on v7 and the run
    writes it outside a unit's commit, so an uncommitted ledger alone never trips
    the dirty-initiative gate: the ticket builds and lands. Ablation (performed):
    drop the `_run_owned_paths` exclusion and the run pauses at `ticket-tree` —
    this FAILS."""
    from conftest import ticket_row
    from test_tickets_engine import _tree

    from bmad_loop.bmadconfig import load_paths

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    engine, adapter = _tickets_worktree_engine(project_v7, tree, plan)
    ledger = load_paths(project_v7.project, want_tickets=True).deferred_work
    assert ledger.is_relative_to(project_v7.initiative_folder), "premise: R8 ledger placement"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b"# Deferred Work\n")
    rel = ledger.relative_to(project_v7.project).as_posix()
    assert git(project_v7.project, "status", "--porcelain", "--", rel).strip(), "premise: dirty"

    summary = engine.run()

    state = load_state(engine.run_dir)
    assert not summary.paused, state.paused_reason
    assert state.tasks["1.1"].phase == Phase.DONE and len(adapter.sessions) == 1
    assert not [e for e in engine.journal.entries() if e.get("kind") == "ticket-pick-halt"]


def test_ignored_plan_in_a_tracked_store_pauses_before_unit_open(project_v7):
    """Under worktree isolation a tracked store (T1) is marked in the mount inside
    the commit window, so a plan the code repo ignores would be left out of the
    unit's commit and deleted with the mount. The pick pauses at `ticket-tree`
    before the unit opens — no task, no session — naming the plan; once it is no
    longer ignored, the resume builds it. Ablation (performed): drop the
    `_gate_ignored_plan` call from `_dispatch_ref` and the unit opens and builds
    — this FAILS."""
    from conftest import ticket_row
    from test_tickets_engine import _builds, _resumed, _tree

    from bmad_loop.model import PAUSE_TICKET_TREE

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    engine, adapter = _tickets_worktree_engine(project_v7, tree, plan)
    rel = plan.relative_to(project_v7.project).as_posix()
    exclude = project_v7.project / ".git" / "info" / "exclude"
    kept = exclude.read_bytes() if exclude.is_file() else b""
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_bytes(kept + f"/{rel}\n".encode())
    assert verify.path_ignored(project_v7.project, plan), "premise: the plan is ignored"

    assert engine.run().paused

    state = load_state(engine.run_dir)
    assert (state.paused_stage, state.paused_story_key) == (PAUSE_TICKET_TREE, "1.1")
    assert str(plan) in (state.paused_reason or "")
    assert state.tasks == {} and adapter.sessions == []
    halts = [e for e in engine.journal.entries() if e.get("kind") == "ticket-pick-halt"]
    assert [(e["ref"], e["cause"]) for e in halts] == [("1.1", "ignored-plan")]

    exclude.write_bytes(kept)
    resumed, adapter = _resumed(engine, tree, [_builds(project_v7, tree, plan)])
    _mount_aware(resumed, tree, project_v7.project).run()

    assert load_state(engine.run_dir).tasks["1.1"].phase == Phase.DONE
    assert len(adapter.sessions) == 1


def _ignore_plan(layout, plan):
    exclude = layout.project / ".git" / "info" / "exclude"
    kept = exclude.read_bytes() if exclude.is_file() else b""
    exclude.parent.mkdir(parents=True, exist_ok=True)
    rel = plan.relative_to(layout.project).as_posix()
    exclude.write_bytes(kept + f"/{rel}\n".encode())
    assert verify.path_ignored(layout.project, plan), "premise: the plan is ignored"


@pytest.mark.parametrize("gate", ["ignored-plan", "dirty-initiative"])
def test_rebinding_an_unbound_task_applies_the_pick_gates(project_v7, gate):
    """A host that died between `_loop` saving the new task and the binding
    attach leaves a registered, unbound task; the resume re-resolves it through
    `_rebind`, which must refuse what a fresh pick would: an ignored T1 plan or
    an unowned edit under the initiative folder pauses at `ticket-tree` before
    the unit opens — the task stays unbound, no session, no worktree.
    Ablation (performed): drop the gate's call from `_rebind` and the unit
    opens and builds — this FAILS."""
    from conftest import ticket_row
    from test_tickets_engine import _tree

    from bmad_loop.engine import RunPaused
    from bmad_loop.model import PAUSE_TICKET_TREE

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    plan = Path(tree.finds["1.1"].plan)
    engine, adapter = _tickets_worktree_engine(project_v7, tree, plan)
    if gate == "ignored-plan":
        _ignore_plan(project_v7, plan)
    else:
        (project_v7.initiative_folder / "operator-notes.md").write_bytes(b"draft\n")
    task = StoryTask("1.1", 0)
    engine.state.tasks["1.1"] = task

    with pytest.raises(RunPaused) as paused:
        engine._run_story(task)

    assert (paused.value.stage, paused.value.story_key) == (PAUSE_TICKET_TREE, "1.1")
    assert task.ticket is None and adapter.sessions == []
    assert git(project_v7.project, "worktree", "list", "--porcelain").count("worktree ") == 1
    halts = [e for e in engine.journal.entries() if e.get("kind") == "ticket-pick-halt"]
    assert [(e["ref"], e["cause"]) for e in halts] == [("1.1", gate)]


# ----------------------------------------- tickets: commits in a store repository
#
# A ticket store with its own repository (T3 nested, T4 external) gets a plan-only
# commit there once the unit's code has merged back and the plan is marked; an
# unversioned store (T2) has nothing to commit and says so once per run. Helpers
# from tests/test_tickets_engine.py (FakeTicketTree; no real `tickets.py` spawn).


def _store_engine(layout, tree, expect, *, merge_strategy="merge", mark_done="auto", **kw):
    """`make_engine` under worktree isolation, the run's topology recorded from the
    real probe as `runsetup` stamps it (asserted to be layout ``expect``)."""
    from test_tickets_engine import _policy, make_engine

    from bmad_loop import ticketstore
    from bmad_loop.bmadconfig import load_paths

    paths = load_paths(layout.project, want_tickets=True)
    topology = ticketstore.assess_store(paths, "worktree")
    assert isinstance(topology, ticketstore.StoreTopology) and topology.layout == expect
    scm = ScmPolicy(isolation="worktree", delete_branch=False, merge_strategy=merge_strategy)
    pol = replace(_policy(), scm=scm, tickets=TicketsPolicy(mark_done=mark_done))
    return make_engine(layout, tree, policy=pol, store_topology=topology.to_dict(), **kw)


def _store_tree(layout, *refs):
    """The fake tree offering ``refs``, every `find` plan under the layout's own
    initiative folder (the fake spells it under the project's `_bmad-output`)."""
    from conftest import ticket_row
    from test_tickets_engine import _tree

    tree = _tree(layout, ready_to_start=tuple(ticket_row(ref) for ref in refs))
    default = layout.project / "_bmad-output" / layout.initiative
    for ref, found in tree.finds.items():
        rel = Path(found.plan).relative_to(default)
        tree.finds[ref] = replace(found, plan=str(layout.initiative_folder / rel))
    return tree


def _store_run(layout, expect, monkeypatch, **kw):
    """One ticket built and merged back over a shared store of layout ``expect``."""
    from test_tickets_engine import _builds_shared, _marking_tree

    tree = _store_tree(layout, "1.1")
    plan = Path(tree.finds["1.1"].plan)
    _marking_tree(tree, plan, monkeypatch)
    engine, _ = _store_engine(
        layout, tree, expect, script=[_builds_shared(layout, tree, plan)], max_stories=1, **kw
    )
    engine.run()
    return engine, tree, plan


def _assert_plan_committed(engine, store, plan):
    from test_tickets_engine import _kinds, _plan_status

    task = load_state(engine.run_dir).tasks["1.1"]
    assert task.phase == Phase.DONE and task.worktree_path and task.commit_sha
    assert (task.ticket_done_pending, task.ticket_park_pending) == (False, "")
    assert _plan_status(plan) == "done"
    body = git(store, "log", "-1", "--format=%B")
    assert body.splitlines()[0] == "chore(tickets): 1.1 done [bmad-loop test-run]"
    assert f"Bmad-Code-Repo: {engine.paths.repo_root.as_posix()}" in body
    assert f"Bmad-Code-Commit: {task.commit_sha}" in body
    assert f"Bmad-Code-Range: {task.baseline_commit}..{task.commit_sha}" in body
    rel = plan.resolve().relative_to(store.resolve()).as_posix()
    assert git(store, "show", "--name-only", "--format=", "HEAD").split() == [rel]
    assert git(store, "status", "--porcelain") == ""
    assert [e["commit"] for e in _kinds(engine, "store-committed")] == [
        verify.rev_parse_head(store)
    ]
    assert git(engine.paths.project, "status", "--porcelain") == ""


def test_t3_mark_done_commits_in_store_repo(project_v7_store_repo, monkeypatch):
    """T3 (the store is its own repository nested in the code checkout): once the
    unit's code has merged back and the plan is marked `done`, the store repository
    gets one `chore(tickets)` commit holding the plan alone, its trailers naming
    the code repository, the unit's commit and its range. Ablation (performed):
    drop the `_commit_marked_plan` call in `_land_post_landing_writes` and the
    plan stays uncommitted in the store — this FAILS."""
    layout = project_v7_store_repo
    engine, tree, plan = _store_run(layout, "T3", monkeypatch)

    _assert_plan_committed(engine, layout.output_folder, plan)
    assert [(m.target, m.outcome) for m in tree.marks] == [("done", "written")]


def test_t3_harvest_carry_rides_the_marked_plan_commit(project_v7_store_repo, monkeypatch):
    """DW-570, T3: an isolated ticket whose task carries one harvested deferral
    the shared ledger does not yet hold reaches the terminal composite, whose
    carry files it into the store's ledger, then `_land_post_landing_writes`.
    `_commit_marked_plan` is the latched publisher of the plan plus the ledger,
    so the carry leaves the ledger to it: no carry commit, the `chore(tickets):
    1.1 done …` commit touches the plan and the ledger with the harvested row at
    HEAD, and no `harvest-carry-uncommitted` row. The harvest is injected at the
    hook (the real `worktree_flow` order runs around it): a full run's own
    harvest lands in the shared ledger at verify time, so the carry would dedupe
    it and never reach a commit.

    Ablation (performed): drop `TicketsEngine._store_publishes_harvest_carry`
    and this FAILS (the carry commits the ledger alone first, and the tickets
    commit holds only the plan)."""
    from test_tickets_engine import _kinds

    from bmad_loop.tickets_engine import TicketsEngine

    layout = project_v7_store_repo
    store = layout.output_folder
    real_carry = TicketsEngine._carry_isolated_ledger_writes
    seen: list[str] = []

    def carry_with_harvest(self, task):
        assert self._post_landing_target(task) == "done"  # premise: a mark is latched
        seen.append(task.story_key)
        task.harvested_deferrals = [
            {
                "origin": "spec-deferred plan-1.1.md",
                "title": "cart totals ignore discounts",
                "reason": "found while building 1.1",
                "location": "src.txt",
                "severity": "medium",
                "source_spec": "plan-1.1.md",
            }
        ]
        real_carry(self, task)

    monkeypatch.setattr(TicketsEngine, "_carry_isolated_ledger_writes", carry_with_harvest)
    engine, _, plan = _store_run(layout, "T3", monkeypatch)

    assert seen == ["1.1"]  # premise: the terminal composite ran
    task = load_state(engine.run_dir).tasks["1.1"]
    assert task.phase == Phase.DONE and task.worktree_path and not task.ticket_done_pending
    assert [e["dw_ids"] for e in _kinds(engine, "harvest-carried")] == [["DW-1"]]
    subjects = git(store, "log", "--format=%s").splitlines()
    assert not [s for s in subjects if s.startswith("chore(deferred-work): carry")], subjects
    assert subjects[0] == "chore(tickets): 1.1 done [bmad-loop test-run]"
    ledger = engine.paths.deferred_work
    rels = {p.resolve().relative_to(store.resolve()).as_posix() for p in (plan, ledger)}
    assert set(git(store, "show", "--name-only", "--format=", "HEAD").split()) == rels
    ledger_rel = ledger.resolve().relative_to(store.resolve()).as_posix()
    assert deferredwork.open_ids(git(store, "show", f"HEAD:{ledger_rel}")) == {"DW-1"}
    assert git(store, "status", "--porcelain") == ""
    assert _kinds(engine, "harvest-carry-uncommitted") == []


def test_t3_tickets_replayed_deferred_harvest_commits_in_store_repo(project_v7_store_repo):
    """DW-570, T3, driven at the seam: the resume replay of an isolated DEFERRED
    ticket's latched harvest (`_replay_unlatched_ledger_carries`). A deferred
    ticket owes no post-landing write, so no store publisher follows and the
    carry commits the harvest in the store itself: exactly one `chore(
    deferred-work): carry harvested findings from 1.1` commit touching only the
    ledger, the store's ledger clean, the latch cleared and no
    `harvest-carry-uncommitted` row.

    Ablation (performed): make `TicketsEngine._store_publishes_harvest_carry`
    `return True` and this FAILS (no carry commit; the harvest stays dirty in the
    store)."""
    from test_tickets_engine import _kinds

    layout = project_v7_store_repo
    store = layout.output_folder
    engine, _ = _store_engine(layout, _store_tree(layout, "1.1"), "T3")
    ledger = engine.paths.deferred_work
    assert ledger.resolve().is_relative_to(store.resolve())  # premise: a store ledger
    task = StoryTask(
        "1.1",
        0,
        phase=Phase.DEFERRED,
        worktree_path=str(engine.paths.repo_root.parent / "unit"),
        harvest_carry_commit_pending=True,
        harvested_deferrals=[
            {
                "origin": "spec-deferred plan-1.1.md",
                "title": "cart totals ignore discounts",
                "reason": "found while building 1.1",
                "location": "src.txt",
                "severity": "medium",
                "source_spec": "plan-1.1.md",
            }
        ],
    )
    engine.state.tasks["1.1"] = task
    engine._save()

    engine._replay_unlatched_ledger_carries()

    assert [e["story_key"] for e in _kinds(engine, "resume-ledger-carry")] == ["1.1"]
    assert [e["dw_ids"] for e in _kinds(engine, "harvest-carried")] == [["DW-1"]]
    subject = "chore(deferred-work): carry harvested findings from 1.1"
    log = [line.split(" ", 1) for line in git(store, "log", "--format=%H %s").splitlines()]
    commits = [sha for sha, s in log if s == subject]
    assert len(commits) == 1, git(store, "log", "--format=%s")
    ledger_rel = ledger.resolve().relative_to(store.resolve()).as_posix()
    assert git(store, "show", "--name-only", "--format=", commits[0]).split() == [ledger_rel]
    assert deferredwork.open_ids(git(store, "show", f"HEAD:{ledger_rel}")) == {"DW-1"}
    assert git(store, "status", "--porcelain", "--", ledger_rel) == ""
    assert task.harvest_carry_commit_pending is False
    assert _kinds(engine, "harvest-carry-uncommitted") == []


def test_squash_merge_back_trailers_name_the_landed_commit(project_v7_store_repo, monkeypatch):
    """A `squash` merge-back lands a different commit than the unit's, and the
    unit branch's teardown leaves the unit's unreachable: the store trailers name
    the target's head, which holds the unit's code. Ablation (performed): pass
    `task.commit_sha` in `_commit_marked_plan` again and this FAILS."""
    layout = project_v7_store_repo
    engine, _, _ = _store_run(layout, "T3", monkeypatch, merge_strategy="squash")

    task = load_state(engine.run_dir).tasks["1.1"]
    assert task.phase == Phase.DONE and task.commit_sha
    repo = engine.paths.repo_root
    landed = verify.rev_parse_head(repo)
    assert landed != task.commit_sha and not verify.is_ancestor(repo, task.commit_sha, landed)
    body = git(layout.output_folder, "log", "-1", "--format=%B")
    assert f"Bmad-Code-Commit: {landed}" in body
    assert f"Bmad-Code-Range: {task.baseline_commit}..{landed}" in body


def test_t4_external_store_commit(project_v7_external_store, monkeypatch):
    """T4 (the store is its own repository outside the code checkout): the same
    plan-only commit lands in the external store repository, the code checkout
    untouched by it."""
    layout = project_v7_external_store
    engine, _, plan = _store_run(layout, "T4", monkeypatch)

    _assert_plan_committed(engine, layout.output_folder, plan)


def test_t2_unversioned_journals_once(project_v7, monkeypatch):
    """T2 (an ignored plain folder): the plan is marked after the merge-back with
    nothing to commit, and `store-unversioned` is journaled once per run — not
    again for a later landing, nor by a resumed process over the same journal.
    Ablation (performed): drop the journal read in `_note_store_unversioned` and
    the resumed process journals it again — this FAILS."""
    from test_tickets_engine import _kinds, _plan_status, _resume

    rel = project_v7.output_folder.relative_to(project_v7.project).as_posix()
    git(project_v7.project, "rm", "-r", "-q", "--cached", rel)
    with (project_v7.project / ".gitignore").open("a", encoding="utf-8") as f:
        f.write(f"/{rel}/\n")
    git(project_v7.project, "add", ".gitignore")
    git(project_v7.project, "commit", "-q", "-m", "the store is ignored")
    engine, tree, plan = _store_run(project_v7, "T2", monkeypatch)

    task = load_state(engine.run_dir).tasks["1.1"]
    assert task.phase == Phase.DONE and not task.ticket_done_pending
    assert _plan_status(plan) == "done"
    assert [e["layout"] for e in _kinds(engine, "store-unversioned")] == ["T2"]
    assert not _kinds(engine, "store-committed")

    for again in (engine, _resume(engine, tree)):
        landed = load_state(engine.run_dir).tasks["1.1"]
        landed.ticket_done_pending = True
        again.state.tasks["1.1"] = landed
        again._land_post_landing_writes(landed)

    assert len(_kinds(engine, "store-unversioned")) == 1
    assert [m.outcome for m in tree.marks] == ["written", "noop", "noop"]


def test_t2_unversioned_journals_under_mark_done_never(project_v7, monkeypatch):
    """T2 under `mark_done = "never"`: no mark and no store repository to commit
    in, so nothing latches — but the session's `built` plan lives on disk alone,
    and `store-unversioned` is still journaled once. Ablation (performed): drop
    the `_note_store_unversioned` call in `_latch_post_landing_writes` and nothing
    is journaled — this FAILS."""
    from test_tickets_engine import _kinds, _plan_status

    rel = project_v7.output_folder.relative_to(project_v7.project).as_posix()
    git(project_v7.project, "rm", "-r", "-q", "--cached", rel)
    with (project_v7.project / ".gitignore").open("a", encoding="utf-8") as f:
        f.write(f"/{rel}/\n")
    git(project_v7.project, "add", ".gitignore")
    git(project_v7.project, "commit", "-q", "-m", "the store is ignored")
    engine, tree, plan = _store_run(project_v7, "T2", monkeypatch, mark_done="never")

    task = load_state(engine.run_dir).tasks["1.1"]
    assert task.phase == Phase.DONE
    assert not (task.ticket_done_pending or task.ticket_park_pending or task.ticket_commit_pending)
    assert _plan_status(plan) == "built" and not tree.marks
    assert not _kinds(engine, "ticket-mark-latched")
    assert [e["layout"] for e in _kinds(engine, "store-unversioned")] == ["T2"]


def test_worktree_open_failed_closes_clock(project, monkeypatch, wall):
    """A worktree open that raises `verify.GitError` defers the unit; the DEFERRED
    save ahead of its notify is what closes the story's worked-time clock, so time
    the engine spends after the deferral (the notify here) is not the story's.
    ABLATION: drop the terminal `clock_close` arm in `Engine._save` and the 1000 s
    notify is banked."""
    from conftest import assert_work_clock_invariants

    import bmad_loop.engine as eng
    from bmad_loop import gates

    def refuse(*_args, **_kwargs):
        wall.tick(7)
        raise verify.GitError("simulated worktree open refusal")

    def slow_notify(*_args, **_kwargs):
        wall.tick(1000)

    monkeypatch.setattr(eng, "open_unit_workspace", refuse)
    monkeypatch.setattr(gates, "notify", slow_notify)
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, adapter = make_engine(project, [], policy=wt_policy())

    engine.run()

    assert adapter.sessions == []
    state = load_state(engine.run_dir)
    task = state.tasks["1-1-a"]
    assert task.phase == Phase.DEFERRED
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (7.0, 7.0, None)
    assert_work_clock_invariants(state)


# --- candidate integration (L2)


def _candidate_events(engine, kind):
    return [e for e in engine.journal.entries() if e["kind"] == kind]


def _commit_on_target(project, name, content):
    (project.project / name).write_text(content)
    git(project.project, "add", "--", name)
    git(project.project, "commit", "-q", "-m", f"operator commits {name}")


def _diverge_after_open(project, monkeypatch, name, content):
    """Commit to the target right after the unit's worktree is cut, so the unit's
    dispatch base is stale by integration time."""
    import bmad_loop.engine as eng

    real_open = eng.open_unit_workspace

    def diverging_open(*a, **k):
        unit = real_open(*a, **k)
        _commit_on_target(project, name, content)
        return unit

    monkeypatch.setattr(eng, "open_unit_workspace", diverging_open)


@pytest.mark.parametrize("merge_strategy", ["merge", "squash", "ff"])
def test_unmoved_target_candidate_integration_is_regression_equivalent(
    project, monkeypatch, merge_strategy
):
    """At max_parallel=1 with an unmoved target the candidate route lands the same
    history shape the direct merge did: a merge commit with parents (target, unit
    commit), one squash commit on the target, or the unit commit itself (ff). The
    candidate is composed, the target advances to it, and it is discarded.

    Ablation: skip the `discard_candidate_worktree` call in `merge_local`'s success
    arm and the candidate-absence assertions FAIL. The first is read when
    `unit-merged` is journaled, because the run-end GC would reap a leaked candidate
    of a DONE unit too and hide the missing discard."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    pre_run_head = rev_parse_head(project.project)
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy=merge_strategy),
    )
    real_append = engine.journal.append
    candidate_at_merged: list[bool] = []

    def record(kind, **fields):
        if kind == "unit-merged":
            candidate_at_merged.append(candidate_worktree_path(engine.run_dir, "1-1-a").exists())
        return real_append(kind, **fields)

    monkeypatch.setattr(engine.journal, "append", record)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    landed = task.integration_candidate["candidate_sha"]
    head = rev_parse_head(project.project)
    assert verify.is_ancestor(project.project, landed, head)
    if merge_strategy == "merge":
        assert git(project.project, "rev-list", "--parents", "-n", "1", landed).split() == [
            landed,
            pre_run_head,
            task.commit_sha,
        ]
    elif merge_strategy == "squash":
        assert git(project.project, "log", "--oneline", "--merges") == ""
        assert git(project.project, "rev-parse", f"{landed}^") == pre_run_head
    else:
        assert landed == task.commit_sha
    assert task.dispatch_base == task.integration_candidate["target_before"] == pre_run_head
    kinds = journal_kinds(engine)
    assert (
        kinds.index("candidate-composed")
        < kinds.index("unit-merge-started")
        < kinds.index("candidate-advanced")
        < kinds.index("unit-merged")
    )
    assert "target-moved" not in kinds
    assert candidate_at_merged == [False]
    assert not candidate_worktree_path(engine.run_dir, "1-1-a").exists()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_dispatch_base_is_the_open_base_and_survives_a_target_move(project, monkeypatch):
    """`dispatch_base` is the target head the unit's worktree was cut from, not the
    head it integrates onto; a target that moved meanwhile is journaled at compose
    and the unit lands on top of it."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    pre_diverge = rev_parse_head(project.project)
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.dispatch_base == pre_diverge
    moved = _candidate_events(engine, "target-moved")
    assert [e["at"] for e in moved] == ["compose"]
    assert moved[0]["expected"] == pre_diverge
    assert task.integration_candidate is not None
    assert task.integration_candidate["target_before"] != pre_diverge
    assert (project.project / "diverge.txt").read_text() == "target moved\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


@pytest.mark.parametrize("worker", [False, True], ids=["ordinary", "worker"])
def test_restart_recut_opens_at_the_target_unless_a_worker(project, worker):
    """A restart re-cut of an ordinary unit opens at the target as it stands now,
    not at the stamped first-dispatch base: an operator's fix committed while the
    run was paused is built on, and ff can still land the rebuilt commit. Only a
    worker run opens at its coordinator-pinned base.

    Ablation (performed): open at `task.dispatch_base or target_branch` for every
    unit -> the `ordinary` row opened at the stale base and FAILED."""

    class _Opened(BaseException):
        pass

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    stale = rev_parse_head(project.project)
    _commit_on_target(project, "operator.txt", "fix while paused\n")
    engine, _ = make_engine(project, [], policy=wt_policy(merge_strategy="ff"))
    engine.state.target_branch = "main"
    if worker:
        engine.state.worker_of = "20990101-000000-c0de"
    task = StoryTask("1-1-a", 1, dispatch_base=stale)
    engine.state.tasks[task.story_key] = task
    bases: list[str] = []

    def record_base(_repo, _paths, _run_id, _key, base, *_a, **_k):
        bases.append(base)
        raise _Opened

    engine._worktree_flow._open_unit_workspace = record_base

    with pytest.raises(_Opened):
        engine._run_isolated(task, lambda _task: None)

    assert bases == [stale if worker else "main"]
    assert task.dispatch_base == stale


def test_target_moved_after_compose_recomposes_once(project):
    """The compare-and-swap pre-check: the target moves after the first compose, so
    the run journals `target-moved` (at=advance) and recomposes on the new head,
    which then lands."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    flow = engine._worktree_flow
    real_prepare = flow._prepare_candidate
    calls: list[int] = []

    def prepare_then_operator_commits(*a, **k):
        cand = real_prepare(*a, **k)
        calls.append(1)
        if len(calls) == 1:
            _commit_on_target(project, "operator.txt", "operator work\n")
        return cand

    flow._prepare_candidate = prepare_then_operator_commits
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert [e["at"] for e in _candidate_events(engine, "target-moved") if e["at"] == "advance"] == [
        "advance"
    ]
    assert len(_candidate_events(engine, "candidate-composed")) == 2
    assert (project.project / "operator.txt").read_text() == "operator work\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not candidate_worktree_path(engine.run_dir, "1-1-a").exists()


def test_target_moving_twice_escalates_and_preserves_the_candidate(project):
    """A target that moves after BOTH composes escalates: nothing is merged, the unit
    branch is kept and the last candidate is preserved for inspection.

    Ablation: allow a third round in `_integration_candidate` and the compose count
    assertion FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    flow = engine._worktree_flow
    real_prepare = flow._prepare_candidate
    calls: list[int] = []

    def prepare_then_operator_commits(*a, **k):
        cand = real_prepare(*a, **k)
        calls.append(1)
        _commit_on_target(project, f"operator-{len(calls)}.txt", "operator work\n")
        return cand

    flow._prepare_candidate = prepare_then_operator_commits
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert len(_candidate_events(engine, "candidate-composed")) == 2
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    cand = candidate_worktree_path(engine.run_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert task.integration_candidate is not None
    assert rev_parse_head(cand) == task.integration_candidate["candidate_sha"]
    assert git(project.project, "log", "-1", "--format=%s") == "operator commits operator-2.txt"
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    assert "moved again" in (engine.state.paused_reason or "")
    assert_escalated_merge_remedy(engine.state.paused_reason or "")


def test_candidate_content_conflict_escalates_and_preserves_the_candidate(project, monkeypatch):
    """A content conflict surfaces while COMPOSING the candidate: the unit escalates
    with its branch kept, nothing lands on the target, the candidate is preserved
    for inspection, and the main checkout is never touched.

    Ablation: make `_escalate_candidate_failure` discard the candidate and the
    preserved-worktree assertion FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    _diverge_after_open(project, monkeypatch, "src.txt", "original\nthe operator's line\n")
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    assert git(project.project, "log", "-1", "--format=%s") == "operator commits src.txt"
    cand = candidate_worktree_path(engine.run_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert git(project.project, "status", "--porcelain") == ""
    reason = engine.state.paused_reason or ""
    assert "content conflict" in reason
    assert "target checkout was not touched" in reason


# --- candidate reuse (DW-660): one parked candidate worktree per run


def _admin_dir(wt: Path) -> str:
    """The `.git/worktrees/<name>` admin dir a linked worktree's gitfile names."""
    return (wt / ".git").read_text().strip().removeprefix("gitdir: ")


def _spy_add_detached(monkeypatch) -> list[Path]:
    """Record every fresh `git worktree add --detach` and delegate to the real one."""
    added: list[Path] = []
    real = verify.worktree_add_detached

    def spy(repo, path, revision):
        added.append(Path(path))
        return real(repo, path, revision)

    monkeypatch.setattr(verify, "worktree_add_detached", spy)
    return added


def _record_composed_admin_dirs(engine, monkeypatch) -> list[str]:
    """The admin dir of every composed candidate, read when `candidate-composed`
    is journaled (the candidate is in place at its `candidates/<unit>` path)."""
    admin: list[str] = []
    real_append = engine.journal.append

    def record(kind, **fields):
        if kind == "candidate-composed":
            admin.append(_admin_dir(Path(fields["path"])))
        return real_append(kind, **fields)

    monkeypatch.setattr(engine.journal, "append", record)
    return admin


def _two_story_engine(project, **scm):
    commit_sprint(project, {"1-1-a": "ready-for-dev", "1-2-b": "ready-for-dev"})
    return make_engine(
        project,
        [
            wt_dev_effect(project, "1-1-a"),
            wt_review_effect(project, "1-1-a", clean=True),
            wt_dev_effect(project, "1-2-b"),
            wt_review_effect(project, "1-2-b", clean=True),
        ],
        policy=wt_policy(merge_strategy="merge", **scm),
    )


def test_second_integration_reuses_the_parked_candidate(project, monkeypatch):
    """Two units landing one after another compose in ONE candidate worktree: the
    first is parked under `candidate-pool/` after its advance, and the second's
    compose moves it into `candidates/1-2-b` and re-points it, with no second
    `git worktree add`. Between them the pool holds exactly that one worktree and
    `candidates/` is gone; the clean finish leaves no pool behind.

    Ablation: turn `release_candidate_worktree` in `merge_local`'s success arm back
    into `discard_candidate_worktree` and the add count and admin-dir assertions
    FAIL."""
    from bmad_loop.workspace import candidate_pool_dir, candidate_pool_path

    engine, _ = _two_story_engine(project)
    added = _spy_add_detached(monkeypatch)
    admin = _record_composed_admin_dirs(engine, monkeypatch)
    real_append = engine.journal.append
    between: list[tuple[bool, list[str], bool]] = []

    def at_second_start(kind, **fields):
        if kind == "story-start" and fields.get("story_key") == "1-2-b":
            pool, pool_dir = candidate_pool_path(engine.run_dir), candidate_pool_dir(engine.run_dir)
            between.append(
                (
                    pool.is_dir()
                    and verify.worktree_is_registered(project.project, pool.resolve()),
                    sorted(p.name for p in pool_dir.iterdir()) if pool_dir.is_dir() else [],
                    candidate_worktrees_dir(engine.run_dir).exists(),
                )
            )
        return real_append(kind, **fields)

    monkeypatch.setattr(engine.journal, "append", at_second_start)
    summary = engine.run()

    assert summary.done == 2 and not summary.paused
    assert between == [(True, ["parked"], False)]
    assert len(added) == 1
    assert added[0].name == "1-1-a"
    assert len(admin) == 2 and admin[0] == admin[1]
    src = (project.project / "src.txt").read_text()
    assert "change for 1-1-a" in src and "change for 1-2-b" in src
    assert "candidate-reuse-degraded" not in journal_kinds(engine)
    assert not candidate_pool_dir(engine.run_dir).exists()
    assert not candidate_worktrees_dir(engine.run_dir).exists()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_recompose_reopens_the_parked_first_round_candidate(project, monkeypatch):
    """A target that moves once between compose and advance parks the first-round
    candidate and the recompose re-points that same worktree at the new head: one
    `git worktree add` for both rounds, and the unit lands on the moved target.

    Ablation: drop the `release_candidate_worktree` call before the recompose round
    in `_integration_candidate` and the add count FAILS (the stale first round is
    reclaimed and a fresh worktree added)."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    added = _spy_add_detached(monkeypatch)
    admin = _record_composed_admin_dirs(engine, monkeypatch)
    flow = engine._worktree_flow
    real_prepare = flow._prepare_candidate
    calls: list[int] = []

    def prepare_then_operator_commits(*a, **k):
        cand = real_prepare(*a, **k)
        calls.append(1)
        if len(calls) == 1:
            _commit_on_target(project, "operator.txt", "operator work\n")
        return cand

    flow._prepare_candidate = prepare_then_operator_commits
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert len(_candidate_events(engine, "candidate-composed")) == 2
    assert len(added) == 1
    assert len(admin) == 2 and admin[0] == admin[1]
    task = engine.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    assert verify.is_ancestor(project.project, task.integration_candidate["candidate_sha"], "main")
    assert (project.project / "operator.txt").read_text() == "operator work\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_failed_candidate_is_never_parked(project, monkeypatch):
    """A compose conflict escalates with the candidate preserved at
    `candidates/<unit>` (on the target head it failed to compose onto): it never
    reaches the pool. That a preserved failure is never adopted is covered by
    `test_a_preserved_failure_is_never_adopted` (tests/test_verify_worktree.py).

    Ablation: release the candidate in `_escalate_candidate_failure` (park on
    escalation) and the preserved-path assertion FAILS (the empty-pool assertion
    does not: `Engine.run`'s exit drops the pool either way)."""
    from bmad_loop.workspace import candidate_pool_dir

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    _diverge_after_open(project, monkeypatch, "src.txt", "original\nthe operator's line\n")
    summary = engine.run()

    assert summary.paused and summary.escalated == 1
    cand = candidate_worktree_path(engine.run_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert rev_parse_head(cand) == rev_parse_head(project.project)
    assert not candidate_pool_dir(engine.run_dir).exists()


@pytest.mark.parametrize("step", ["checkout_detach_force", "clean_untracked_all"])
def test_repoint_failure_falls_back_to_a_fresh_candidate(project, monkeypatch, step):
    """A re-point that fails discards the parked worktree, journals
    `candidate-reuse-degraded` for the unit being composed, and composes in a
    fresh worktree as before: both units still land.

    Ablation: drop the `on_degraded` report in `_adopt_candidate_pool` and the
    journal assertion FAILS."""
    from bmad_loop.workspace import candidate_pool_dir

    engine, _ = _two_story_engine(project)
    added = _spy_add_detached(monkeypatch)

    def refuse(*_a, **_k):
        raise verify.GitError(f"{step} refused")

    monkeypatch.setattr(verify, step, refuse)
    summary = engine.run()

    assert summary.done == 2 and not summary.paused
    rows = _candidate_events(engine, "candidate-reuse-degraded")
    assert [r["story_key"] for r in rows] == ["1-2-b"]
    assert f"{step} refused" in rows[0]["error"]
    assert [p.name for p in added] == ["1-1-a", "1-2-b"]
    src = (project.project / "src.txt").read_text()
    assert "change for 1-1-a" in src and "change for 1-2-b" in src
    assert not candidate_pool_dir(engine.run_dir).exists()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_park_failure_discards_the_candidate_and_journals(project, monkeypatch):
    """A park that git refuses (a locked worktree, one holding submodules) discards
    the candidate as before and journals `candidate-reuse-degraded`; it never
    raises, the unit still lands, and the next compose adds a fresh worktree.

    Ablation: drop the `on_degraded` report in `release_candidate_worktree` and the
    journal assertion FAILS."""
    from bmad_loop.workspace import candidate_pool_dir

    engine, _ = _two_story_engine(project)
    added = _spy_add_detached(monkeypatch)

    def refuse(*_a, **_k):
        raise verify.GitError("worktree move refused")

    monkeypatch.setattr(verify, "worktree_move", refuse)
    summary = engine.run()

    assert summary.done == 2 and not summary.paused
    rows = _candidate_events(engine, "candidate-reuse-degraded")
    assert [r["story_key"] for r in rows] == ["1-1-a", "1-2-b"]
    assert all("worktree move refused" in r["error"] for r in rows)
    assert [p.name for p in added] == ["1-1-a", "1-2-b"]
    assert not candidate_pool_dir(engine.run_dir).exists()
    assert not candidate_worktrees_dir(engine.run_dir).exists()
    assert [p.resolve() for p in worktree_list(project.project)] == [project.project.resolve()]


def test_a_run_leaving_its_loop_paused_keeps_no_parked_candidate(project):
    """Reuse spans one engine process: a run that pauses after a unit landed (here
    a `post_merge` hook pauses it, with the candidate already parked) drops the
    pool on its way out, so a paused run holds no extra checkout of the target.

    Ablation: drop the `drop_candidate_pool` call in `Engine.run`'s exit and the
    pool assertions FAIL."""
    from bmad_loop.engine import RunPaused
    from bmad_loop.workspace import candidate_pool_dir, candidate_pool_path

    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=wt_policy(merge_strategy="merge"),
    )
    original_emit = engine._emit
    parked_at_pause: list[bool] = []

    def pausing_emit(stage, *args, **kwargs):
        if stage == "post_merge":
            parked_at_pause.append(candidate_pool_path(engine.run_dir).is_dir())
            raise RunPaused("operator gate after the merge", "test-gate", "1-1-a")
        return original_emit(stage, *args, **kwargs)

    engine._emit = pausing_emit
    summary = engine.run()

    assert summary.paused and parked_at_pause == [True]
    assert not candidate_pool_dir(engine.run_dir).exists()
    pool = candidate_pool_path(engine.run_dir).resolve()
    assert pool not in [p.resolve() for p in worktree_list(project.project)]


def _spy_candidate_verify(engine, monkeypatch, *, candidate_cmd: str | None = None):
    """Record every `[verify]` command pass's cwd (resolved) and delegate to the
    real runner; with ``candidate_cmd`` a pass in a candidate worktree runs that
    command instead, so only the integration candidate's verify can fail."""
    ran: list[Path] = []
    real_run = verify.run_verify_commands
    candidates = candidate_worktrees_dir(engine.run_dir).resolve()

    def counting_run(policy, cwd):
        where = Path(cwd).resolve()
        ran.append(where)
        if candidate_cmd is not None and where.is_relative_to(candidates):
            policy = replace(policy, verify=replace(policy.verify, commands=(candidate_cmd,)))
        return real_run(policy, cwd)

    monkeypatch.setattr(verify, "run_verify_commands", counting_run)
    return ran


def _candidate_verify_row(engine) -> dict:
    (row,) = _candidate_events(engine, "candidate-verify")
    return row


def _verified_wt_policy(**scm) -> Policy:
    return replace(wt_policy(**scm), verify=VerifyPolicy(commands=(_OK,)))


def _assert_candidate_unrecorded(engine, ran: list[Path]) -> None:
    candidates = candidate_worktrees_dir(engine.run_dir).resolve()
    assert ran, "the unit's own verify should have run"
    assert not [p for p in ran if p.is_relative_to(candidates)]


def test_candidate_verify_is_reused_when_the_target_is_unmoved(project, monkeypatch):
    """An unmoved target whose candidate tree equals the unit commit's reuses the
    unit's own post-session `[verify]`: no command pass runs in the candidate.

    Ablation: force the reuse branch off in `_verify_candidate_or_escalate` and the
    candidate cwd shows up in `ran` (and the row reads `ran`/`tree-differs`): FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge"),
    )
    ran = _spy_candidate_verify(engine, monkeypatch)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    _assert_candidate_unrecorded(engine, ran)
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("reused", "unmoved", True)
    task = engine.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    assert task.integration_candidate["verify"] == "reused"
    assert task.integration_candidate["verify_ok"] is True


def test_candidate_verify_runs_when_the_composed_tree_differs_on_an_unmoved_target(
    project, monkeypatch
):
    """`if-moved` with an unmoved target still runs `[verify]` in the candidate when
    the composed tree differs from the unit commit's (a hook-rewritten compose):
    the reused verify would vouch for bytes it never saw. The compose is faulted
    by committing one extra file in the candidate right after the real merge.

    Ablation (performed): make the tree comparison in
    `_verify_candidate_or_escalate` always equal and the row reads
    `reused`/`unmoved` with no candidate pass in `ran`: FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge", verify_candidate="if-moved"),
    )
    candidates = candidate_worktrees_dir(engine.run_dir).resolve()
    real_merge = verify.merge_branch

    def merge_then_rewrite(repo, *a, **k):
        staged = real_merge(repo, *a, **k)
        if Path(repo).resolve().is_relative_to(candidates):
            (Path(repo) / "hook-added.txt").write_text("rewritten by a hook\n")
            git(Path(repo), "add", "--", "hook-added.txt")
            git(Path(repo), "commit", "-q", "-m", "hook rewrites the compose")
        return staged

    monkeypatch.setattr(verify, "merge_branch", merge_then_rewrite)
    ran = _spy_candidate_verify(engine, monkeypatch)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.DONE
    assert candidate_worktree_path(engine.run_dir, "1-1-a").resolve() in ran
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("ran", "tree-differs", True)
    assert task.integration_candidate is not None
    assert task.integration_candidate["verify"] == "ran"
    assert (project.project / "hook-added.txt").read_text() == "rewritten by a hook\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def _target_commit(project, subject: str) -> str:
    return git(project.project, "log", "-1", "--format=%H", f"--grep={subject}")


def test_stale_base_merge_verifies_the_composed_candidate(project, monkeypatch):
    """A target that moved since the unit was cut runs `[verify]` in the composed
    candidate before the target advances; the merge then lands on top of the
    moved target and the candidate is discarded."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    ran = _spy_candidate_verify(engine, monkeypatch)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert candidate_worktree_path(engine.run_dir, "1-1-a").resolve() in ran
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("ran", "moved", True)
    task = engine.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    landed = task.integration_candidate["candidate_sha"]
    diverge = _target_commit(project, "operator commits diverge.txt")
    assert git(project.project, "rev-list", "--parents", "-n", "1", landed).split() == [
        landed,
        diverge,
        task.commit_sha,
    ]
    assert verify.is_ancestor(project.project, landed, rev_parse_head(project.project))
    assert (project.project / "diverge.txt").read_text() == "target moved\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not candidate_worktree_path(engine.run_dir, "1-1-a").exists()


def test_stale_base_squash_verifies_and_lands_linearly(project, monkeypatch):
    """The squash twin: the candidate verifies, and the landed squash commit sits
    directly on the moved target with no merge commit in history."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="squash"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    ran = _spy_candidate_verify(engine, monkeypatch)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert candidate_worktree_path(engine.run_dir, "1-1-a").resolve() in ran
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("ran", "moved", True)
    task = engine.state.tasks["1-1-a"]
    assert task.integration_candidate is not None
    landed = task.integration_candidate["candidate_sha"]
    assert git(project.project, "log", "--oneline", "--merges") == ""
    diverge = _target_commit(project, "operator commits diverge.txt")
    assert git(project.project, "rev-parse", f"{landed}^") == diverge
    assert verify.is_ancestor(project.project, landed, rev_parse_head(project.project))
    assert (project.project / "diverge.txt").read_text() == "target moved\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()
    assert not candidate_worktree_path(engine.run_dir, "1-1-a").exists()


def test_stale_base_ff_escalates_and_keeps_the_branch(project, monkeypatch):
    """`ff` cannot land a unit whose base the target moved past: the compose is
    refused by git, the unit branch is kept, the target stays on the operator's
    commit, and the reason names the stale base and the way out.

    Ablation: drop the ff clause in `_escalate_candidate_failure` and the "cannot
    land" assertion FAILS. The remedy is a strategy switch and the adopt: a hand
    rebase cannot help, because the adopt commits the kept branch onto its original
    base (DW-683)."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="ff"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    assert engine.state.tasks["1-1-a"].phase == Phase.ESCALATED
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    reason = engine.state.paused_reason or ""
    assert "cannot land a unit whose base the target has moved past" in reason
    assert "refused by git before it started" in reason
    assert "switch [scm] merge_strategy to merge or squash" in reason
    assert "rebase the kept branch onto the target" not in reason
    assert_escalated_merge_remedy(reason)
    assert reason.index("merge_strategy to merge") < reason.index("--adopt-branch")
    diverge = _target_commit(project, "operator commits diverge.txt")
    assert rev_parse_head(project.project) == diverge
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()


def test_candidate_verify_failure_preserves_the_candidate_and_escalates(project, monkeypatch):
    """A candidate whose `[verify]` fails never lands: the unit escalates with its
    branch kept, the target stays where the operator left it, and the failing
    candidate is preserved as a registered worktree for inspection.

    Ablation: skip the escalation on a not-ok outcome in
    `_verify_candidate_or_escalate` and the unit lands: FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    _spy_candidate_verify(engine, monkeypatch, candidate_cmd=_FAIL)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    diverge = _target_commit(project, "operator commits diverge.txt")
    assert rev_parse_head(project.project) == diverge
    assert "change for 1-1-a" not in (project.project / "src.txt").read_text()
    cand = candidate_worktree_path(engine.run_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert task.integration_candidate is not None
    assert rev_parse_head(cand) == task.integration_candidate["candidate_sha"]
    assert task.integration_candidate["verify"] == "ran"
    assert task.integration_candidate["verify_ok"] is False
    reason = engine.state.paused_reason or ""
    assert "failed [verify]" in reason
    assert "preserved at" in reason
    assert "environment fault" not in reason
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("ran", "moved", False)
    stages = [
        e["verification_stage"]
        for e in engine.journal.entries()
        if e["kind"] == "verify-command-result"
    ]
    assert "candidate" in stages


def test_verify_candidate_always_runs_on_an_unmoved_target(project, monkeypatch):
    """`verify_candidate = "always"` runs the candidate's `[verify]` even when the
    unit could reuse its own pass."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge", verify_candidate="always"),
    )
    ran = _spy_candidate_verify(engine, monkeypatch)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    assert candidate_worktree_path(engine.run_dir, "1-1-a").resolve() in ran
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("ran", "always", True)
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_verify_candidate_never_skips_on_a_moved_target(project, monkeypatch):
    """`verify_candidate = "never"` lands a stale-base unit without running
    `[verify]` in its candidate."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=_verified_wt_policy(merge_strategy="merge", verify_candidate="never"),
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    ran = _spy_candidate_verify(engine, monkeypatch, candidate_cmd=_FAIL)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused
    _assert_candidate_unrecorded(engine, ran)
    row = _candidate_verify_row(engine)
    assert (row["verify"], row["cause"], row["verify_ok"]) == ("skipped", "never", None)
    assert (project.project / "diverge.txt").read_text() == "target moved\n"
    assert "change for 1-1-a" in (project.project / "src.txt").read_text()


def test_candidate_verify_env_fault_escalates_naming_the_environment(project, monkeypatch):
    """A candidate `[verify]` command exiting with `[verify] env_fault_rc` is an
    environment fault, not an incompatibility: the unit escalates with the
    candidate preserved, and the reason says the environment stopped the pass.

    Ablation: drop the env-fault prefix and the "environment fault" assertion
    FAILS."""
    commit_sprint(project, {"1-1-a": "ready-for-dev"})
    policy = replace(
        wt_policy(merge_strategy="merge"), verify=VerifyPolicy(commands=(_OK,), env_fault_rc=75)
    )
    engine, _ = make_engine(
        project,
        [wt_dev_effect(project, "1-1-a"), wt_review_effect(project, "1-1-a", clean=True)],
        policy=policy,
    )
    _diverge_after_open(project, monkeypatch, "diverge.txt", "target moved\n")
    _spy_candidate_verify(engine, monkeypatch, candidate_cmd="exit 75")
    summary = engine.run()

    assert summary.paused and summary.escalated == 1 and not summary.crashed
    task = engine.state.tasks["1-1-a"]
    assert task.phase == Phase.ESCALATED
    assert branch_exists(project.project, "bmad-loop/test-run/1-1-a")
    reason = engine.state.paused_reason or ""
    assert "an environment fault stopped [verify] on the integration candidate — " in reason
    assert "failed [verify]" in reason
    cand = candidate_worktree_path(engine.run_dir, "1-1-a").resolve()
    assert cand in [p.resolve() for p in worktree_list(project.project)]
    assert task.integration_candidate is not None
    assert task.integration_candidate["verify_ok"] is False
