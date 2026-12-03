"""Phase 2: the bundled Test Architect Enterprise (TEA) plugin.

Four layers:

  * **manifest** — the shipped ``data/plugins/tea`` loads as a builtin, trust-gated
    ``[python]`` plugin with the six TEA workflows and the enable/blocking settings;
  * **readiness gate** — ``TeaPlugin.validate`` fails fast when TEA is not installed
    (``require_tea`` on), passes when it is, and is skipped when ``require_tea`` is off;
  * **injection (runs)** — enabling ``tea`` injects three ``post_dev_phase`` + three
    ``post_review_result`` sessions, in order, for a normal story run;
  * **injection (sweeps)** — a ``SweepEngine`` bundle drives the same six workflows
    through the inherited pipeline, with no sweep-specific code;
  * **enable setting** — ``automate_enabled = false`` suppresses just that workflow.

The injected sessions are scripted with the same ``workflow_effect`` stand-in used
by ``test_plugin_workflows`` (capture the spec, return a status) so we assert the
prompt label / task_id and the ``workflow-start``/``-end`` journal trail without a
real TEA install or CLI.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path, PurePosixPath

import pytest
from conftest import (
    bundle_dev_effect,
    bundle_review_effect,
    dev_effect,
    review_effect,
    write_ledger,
    write_sprint,
)

from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.engine import Engine
from bmad_loop.journal import Journal, load_state
from bmad_loop.model import RunState, TicketBinding, TokenUsage
from bmad_loop.plugins import PluginError, PluginRegistry, get_plugin, load_plugins
from bmad_loop.plugins.model import PluginManifest
from bmad_loop.policy import GatesPolicy, NotifyPolicy, PluginsPolicy, Policy
from bmad_loop.sweep import DecisionPrompter, SweepEngine

QUIET = NotifyPolicy(desktop=False, file=True)

# the canonical TEA workflow firing order: three at post_dev_phase (role=dev),
# then three at post_review_result (role=review).
DEV_STEPS = ("td", "atdd", "automate")
REVIEW_STEPS = ("trace", "nfr", "review")


# ----------------------------------------------------------------- harness


def install_tea(project) -> None:
    """Stand in for a real ``npx bmad-method install`` (Test Architect): write the
    one file the readiness gate probes for."""
    cfg = project.project / "_bmad" / "tea"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.yaml").write_text(
        "test_artifacts: '{project-root}/_bmad-output/test-artifacts'\n", encoding="utf-8"
    )


def tea_policy(**settings) -> Policy:
    return Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        plugins=PluginsPolicy(enabled=("tea",), settings={"tea": settings}),
    )


def _tea_instance(**settings):
    """A ``TeaPlugin`` built straight from the bundled module, for unit-testing
    ``validate`` without standing up an engine."""
    path = os.path.join(get_plugin("tea").scripts_dir, "tea_plugin.py")
    spec = importlib.util.spec_from_file_location("tea_plugin_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    full = {"require_tea": True}
    full.update(settings)
    return mod.TeaPlugin(PluginManifest(name="tea", api_version=1), full)


def write_gate_artifact(project, gate: str, verdict: str) -> None:
    """Stand in for a real TEA gate run: write the gate's decision artifact under
    the configured ``test_artifacts`` dir, in the shape that gate's workflow emits.
    ``verdict`` is the canonical PASS/CONCERNS/FAIL/WAIVED outcome."""
    art = project.project / "_bmad-output" / "test-artifacts"
    art.mkdir(parents=True, exist_ok=True)
    if gate == "trace":
        (art / "gate-decision.json").write_text(
            json.dumps({"schema_version": "0.1.0", "gate_status": verdict}), encoding="utf-8"
        )
    elif gate == "nfr":
        (art / "nfr-assessment.md").write_text(
            f"# NFR Evidence Audit - Feature\n\n**Overall Status:** {verdict} ✅\n",
            encoding="utf-8",
        )
    elif gate == "review":
        recommendation = {
            "FAIL": "Block",
            "CONCERNS": "Request Changes",
            "PASS": "Approve with Comments",
            "WAIVED": "Approve",
        }[verdict]
        (art / "test-review.md").write_text(
            f"# Test Quality Review\n\n**Recommendation**: {recommendation}\n", encoding="utf-8"
        )
    else:  # pragma: no cover - guard against a typo in a test
        raise ValueError(f"unknown gate {gate!r}")


def gate_session(project, gate: str, verdict: str, captured: list):
    """A gate session that writes its decision report during the gate visit, as a
    real TEA gate session does (so the report is fresh against the engine's stamp)."""

    def effect(spec):
        write_gate_artifact(project, gate, verdict)
        return workflow_effect(captured)(spec)

    return effect


def pre_commit_ctx(project, **fields):
    """A minimal pre_commit HookContext pointing at the project tree (isolation =
    none: worktree == repo root), for unit-testing ``on_pre_commit`` directly."""
    from bmad_loop.plugins.context import HookContext

    fields.setdefault("story_key", "1-1-a")
    fields.setdefault("shared", {})
    return HookContext(
        "pre_commit",
        worktree=str(project.project),
        repo_root=str(project.project),
        **fields,
    )


def workflow_effect(captured: list, status: str = "completed"):
    """Scripted stand-in for an injected TEA session: record the spec, return a
    status (mirrors test_plugin_workflows)."""
    from bmad_loop.adapters.base import SessionResult

    def effect(spec):
        captured.append(spec)
        return SessionResult(status=status, result_json={})

    return effect


def make_engine(project, script, registry, policy):
    run_dir = project.project / ".bmad-loop" / "runs" / "tea-run"
    adapter = MockAdapter(script, usage_per_session=TokenUsage(input_tokens=10, output_tokens=5))
    state = RunState(run_id="tea-run", project=str(project.project), started_at="now")
    return Engine(
        paths=project,
        policy=policy,
        adapter=adapter,
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        registry=registry,
    )


def make_sweep(project, script, registry, policy):
    run_dir = project.project / ".bmad-loop" / "runs" / "tea-sweep"
    adapter = MockAdapter(script, usage_per_session=TokenUsage(input_tokens=10, output_tokens=5))
    state = RunState(run_id="tea-sweep", project=str(project.project), started_at="now")
    prompter = DecisionPrompter(input_fn=lambda _: "", print_fn=lambda _line: None)
    return SweepEngine(
        paths=project,
        policy=policy,
        adapter=adapter,
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        prompter=prompter,
        registry=registry,
    )


def workflow_trail(engine) -> tuple[list, list]:
    """(start, end) workflow names from the journal, in order."""
    entries = engine.journal.entries()
    starts = [(e["plugin"], e["workflow"]) for e in entries if e["kind"] == "workflow-start"]
    ends = [e["workflow"] for e in entries if e["kind"] == "workflow-end"]
    return starts, ends


# =============================================================== manifest


def test_builtin_tea_plugin_loads():
    plugins = load_plugins()
    assert "tea" in plugins
    tea = plugins["tea"]
    assert tea.python is not None and tea.python.cls == "TeaPlugin"
    # scripts_dir points at the bundled plugin dir (for {scripts} + module load)
    assert tea.scripts_dir.replace("\\", "/").endswith("data/plugins/tea")
    # TEA runtime + compiled skills are gitignored; seed them into worktrees.
    assert "_bmad/**" in tea.seed_globs


def test_builtin_tea_plugin_workflows_shape():
    tea = get_plugin("tea")
    by_name = {w.name: w for w in tea.workflows}
    assert set(by_name) == set(DEV_STEPS) | set(REVIEW_STEPS)
    for name in DEV_STEPS:
        assert by_name[name].stage == "post_dev_phase" and by_name[name].role == "dev"
    for name in REVIEW_STEPS:
        # gates bind to pre_commit_gate (fires on EVERY path into a commit),
        # not post_review_result (fires only when the review loop runs)
        assert by_name[name].stage == "pre_commit_gate" and by_name[name].role == "review"
    # ship advisory: nothing blocking in the manifest (operators flip *_blocking).
    assert not any(w.blocking for w in tea.workflows)
    # prompts name the explicit TEA workflow/skill so they degrade across CLIs.
    assert "bmad-testarch-automate" in by_name["automate"].prompt


def test_builtin_tea_plugin_settings_schema():
    tea = get_plugin("tea")
    by_key = {s.key: s for s in tea.settings}
    assert set(by_key) == {
        "require_tea",
        "td_enabled",
        "atdd_enabled",
        "automate_enabled",
        "trace_enabled",
        "nfr_enabled",
        "review_enabled",
        "trace_blocking",
        "nfr_blocking",
        "review_blocking",
    }
    assert by_key["require_tea"].type == "bool" and by_key["require_tea"].default is True
    # gate steps ship advisory (blocking default false); operators opt in.
    assert by_key["nfr_blocking"].default is False


def test_tea_is_trust_gated():
    """The [python] readiness gate is never built unless tea is in [plugins] enabled
    (and building the registry does not run validate, so no TEA install is needed)."""
    off = PluginRegistry.build(policy=Policy())
    assert off.get("tea").instance is None  # untrusted: not enabled

    on = PluginRegistry.build(policy=tea_policy())
    assert type(on.get("tea").instance).__name__ == "TeaPlugin"
    # not active -> its workflows stay inert when tea is not enabled
    assert off.workflows_for("post_dev_phase") == []


# ============================================================ readiness gate


def test_readiness_raises_when_tea_absent(project):
    # no _bmad/tea/config.yaml in the project + require_tea on -> fail fast.
    with pytest.raises(PluginError, match="not .*installed"):
        _tea_instance(require_tea=True).validate_project(Policy(), project.project)


def test_readiness_passes_when_tea_present(project):
    install_tea(project)
    _tea_instance(require_tea=True).validate_project(Policy(), project.project)  # no raise


def test_readiness_skipped_when_require_tea_false(project):
    # TEA absent, but the gate is disabled -> validate is a no-op.
    _tea_instance(require_tea=False).validate_project(Policy(), project.project)  # no raise


def test_validate_project_reads_selected_project_not_cwd(project, tmp_path, monkeypatch):
    """The readiness gate probes the project it is handed, never the process cwd: a
    run launched from elsewhere (`--project`) still sees the selected install."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    install_current_tea(project)
    _tea_instance(require_tea=True).validate_project(Policy(), project.project)  # no raise
    # and an install in cwd does not stand in for a selected project that has none
    (project.project / "_bmad" / "config.toml").unlink()
    (project.project / "_bmad" / "custom" / "config.toml").unlink()
    (project.project / "_bmad" / "custom" / "config.user.toml").unlink()
    (elsewhere / "_bmad" / "tea").mkdir(parents=True)
    (elsewhere / "_bmad" / "tea" / "config.yaml").write_text(
        "test_artifacts: x\n", encoding="utf-8"
    )
    with pytest.raises(PluginError, match="not .*installed"):
        _tea_instance(require_tea=True).validate_project(Policy(), project.project)


def test_validate_project_accepts_modules_tea_table_without_key(project):
    """A `[modules.tea]` table that leaves `test_artifacts` unset is a current install
    on TEA's default location, not a missing one."""
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("[modules.tea]\nother = 1\n", encoding="utf-8")
    _tea_instance(require_tea=True).validate_project(Policy(), project.project)  # no raise


@pytest.mark.parametrize("value", ['""', '"   "'])
def test_validate_rejects_blank_test_artifacts(project, value):
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(f"[modules.tea]\ntest_artifacts = {value}\n", encoding="utf-8")
    with pytest.raises(PluginError, match="modules.tea.test_artifacts.*must not be empty"):
        _tea_instance(require_tea=True).validate_project(Policy(), project.project)


@pytest.mark.parametrize("value", ["42", "true", '["a"]'])
def test_validate_rejects_non_string_test_artifacts(project, value):
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(f"[modules.tea]\ntest_artifacts = {value}\n", encoding="utf-8")
    with pytest.raises(PluginError, match="modules.tea.test_artifacts.*must be a string"):
        _tea_instance(require_tea=True).validate_project(Policy(), project.project)


def test_seed_globs_include_bmod_tea():
    """TeA skills read their knowledge from `{skill-root}/../bmod-tea/knowledge`, so
    every compiled-skill home that seeds the workflow skills seeds `bmod-tea` too."""
    globs = get_plugin("tea").seed_globs
    for home in (".claude", ".agents", ".gemini", ".agent"):
        assert str(PurePosixPath(home, "skills", "bmod-tea")) in globs


def test_registry_validate_requires_project():
    """`PluginRegistry.validate` has no cwd fallback: a caller that forgets the
    project fails at the call, not by validating whatever directory it runs in."""
    reg = PluginRegistry.build(policy=tea_policy())
    with pytest.raises(TypeError, match="project"):
        reg.validate(Policy())  # type: ignore[call-arg]


def test_engine_construction_fails_fast_without_tea(project, monkeypatch):
    """The engine runs registry.validate() at startup; an enabled tea plugin with
    no TEA install fails construction before any story runs."""
    monkeypatch.chdir(project.project)  # no TEA installed
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)
    with pytest.raises(PluginError, match="not .*installed"):
        make_engine(project, [], reg, policy)


# ========================================================== injection (runs)


def test_runs_inject_six_tea_workflows_in_order(project, monkeypatch):
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)

    captured: list = []
    script = [
        dev_effect(project, "1-1-a"),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd
        workflow_effect(captured),  # automate
        review_effect(project, "1-1-a", clean=True),
        workflow_effect(captured),  # trace
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.done == 1
    # six injected sessions: dev steps before review steps, task_id = story.<plugin>.<wf>-seq
    assert [s.task_id for s in captured] == [
        "1-1-a-tea.td-1",
        "1-1-a-tea.atdd-1",
        "1-1-a-tea.automate-1",
        "1-1-a-tea.trace-1",
        "1-1-a-tea.nfr-1",
        "1-1-a-tea.review-1",
    ]
    starts, ends = workflow_trail(engine)
    assert starts == [("tea", n) for n in DEV_STEPS + REVIEW_STEPS]
    assert ends == list(DEV_STEPS + REVIEW_STEPS)


def test_gates_run_even_when_review_loop_is_skipped(project, monkeypatch):
    """The hey-dad regression: with review.trigger="recommended" (the default)
    and a dev session that recommends no follow-up, the orchestrator review loop
    never runs, so post_review_result never fires. The gates bind to
    pre_commit_gate, which fires on the skip path too — the three gate sessions
    must still run, at that stage, before the story commits."""
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)

    captured: list = []
    script = [
        dev_effect(project, "1-1-a", followup_review=False),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd
        workflow_effect(captured),  # automate
        # NO review session: the review loop is skipped entirely
        workflow_effect(captured),  # trace
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.done == 1
    # gate seq is task.review_cycle — still 0 here, since no review ever ran
    assert [s.task_id for s in captured] == [
        "1-1-a-tea.td-1",
        "1-1-a-tea.atdd-1",
        "1-1-a-tea.automate-1",
        "1-1-a-tea.trace-0",
        "1-1-a-tea.nfr-0",
        "1-1-a-tea.review-0",
    ]
    entries = engine.journal.entries()
    kinds = [e["kind"] for e in entries]
    assert "review-skipped" in kinds  # the review loop really was skipped
    gate_starts = [
        e for e in entries if e["kind"] == "workflow-start" and e["workflow"] in REVIEW_STEPS
    ]
    assert [e["workflow"] for e in gate_starts] == list(REVIEW_STEPS)
    assert all(e["stage"] == "pre_commit_gate" for e in gate_starts)
    # every gate finished before the commit landed
    assert max(i for i, k in enumerate(kinds) if k == "workflow-end") < kinds.index("story-done")


def test_blocking_gate_fail_escalates_even_when_review_skipped(project, monkeypatch):
    """End-to-end enforcement on the skip path (the half of the hey-dad failure
    that made *_blocking inert): a FAIL nfr artifact with nfr_blocking=true must
    escalate at commit — the story must NOT land — even though the review loop
    never ran."""
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy(nfr_blocking=True)
    reg = PluginRegistry.build(project.project, policy)

    script = [
        dev_effect(project, "1-1-a", followup_review=False),
        workflow_effect([]),  # td
        workflow_effect([]),  # atdd
        workflow_effect([]),  # automate
        workflow_effect([]),  # trace
        gate_session(project, "nfr", "FAIL", []),  # nfr writes its FAIL report
        workflow_effect([]),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.escalated == 1
    assert summary.done == 0
    assert summary.paused  # pre_commit pause-veto escalates + pauses the run
    kinds = [e["kind"] for e in engine.journal.entries()]
    assert "story-escalated" in kinds and "story-done" not in kinds


def test_automate_enabled_false_suppresses_only_that_step(project, monkeypatch):
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy(automate_enabled=False)
    reg = PluginRegistry.build(project.project, policy)

    captured: list = []
    script = [
        dev_effect(project, "1-1-a"),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd  (no automate)
        review_effect(project, "1-1-a", clean=True),
        workflow_effect(captured),  # trace
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.done == 1
    starts, _ = workflow_trail(engine)
    fired = [w for _, w in starts]
    assert fired == ["td", "atdd", "trace", "nfr", "review"]
    assert "automate" not in fired


# ========================================================= injection (sweeps)


def test_sweep_bundle_drives_the_same_tea_workflows(project, monkeypatch):
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_ledger(project, {"DW-1": "open"})
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)

    from conftest import triage_effect

    plan = {
        "workflow": "deferred-sweep-triage",
        "open_ids": ["DW-1"],
        "already_resolved": [],
        "bundles": [{"name": "thing", "dw_ids": ["DW-1"], "intent": "fix it"}],
        "blocked": [],
        "skip": [],
        "decisions": [],
        "escalations": [],
    }
    captured: list = []
    script = [
        triage_effect(plan),
        bundle_dev_effect(project, "thing", ["DW-1"]),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd
        workflow_effect(captured),  # automate
        bundle_review_effect(project, "thing"),
        workflow_effect(captured),  # trace
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_sweep(project, script, reg, policy)
    summary = engine.run()

    assert not summary.paused
    # the bundle (story_key dw-thing) drove the same six TEA workflows in order
    assert [s.task_id for s in captured] == [
        "dw-thing-tea.td-1",
        "dw-thing-tea.atdd-1",
        "dw-thing-tea.automate-1",
        "dw-thing-tea.trace-1",
        "dw-thing-tea.nfr-1",
        "dw-thing-tea.review-1",
    ]
    starts, _ = workflow_trail(engine)
    assert starts == [("tea", n) for n in DEV_STEPS + REVIEW_STEPS]
    wf_starts = [e for e in engine.journal.entries() if e["kind"] == "workflow-start"]
    assert all(e["story_key"] == "dw-thing" for e in wf_starts)


# ===================================================== gate enforcement (unit)
# on_pre_commit parsing + veto matrix, driven directly against a HookContext so
# the artifact shapes + fail-open paths are pinned without standing up an engine.


@pytest.mark.parametrize(
    "verdict,blocks",
    [("FAIL", True), ("CONCERNS", True), ("PASS", False), ("WAIVED", False)],
)
def test_blocking_trace_gate_verdict_matrix(project, verdict, blocks):
    """A blocking trace gate escalates (pause) only on FAIL/CONCERNS; PASS and an
    explicit WAIVER land cleanly."""
    write_gate_artifact(project, "trace", verdict)
    ctx = pre_commit_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    if blocks:
        veto = ctx.resolved_veto()
        assert veto is not None and veto.action == "pause"
        assert verdict in veto.reason
    else:
        assert not ctx.vetoed
    # the parsed verdict is recorded as a per-unit breadcrumb either way (an
    # unstamped context reads the report regardless of its age).
    assert ctx.shared["tea_gates"]["1-1-a"]["trace"] == {
        "verdict": verdict,
        "outcome": "unstamped",
        "report": "_bmad-output/test-artifacts/gate-decision.json",
    }


def test_blocking_nfr_markdown_gate_escalates(project):
    """The NFR gate has no JSON; a FAIL parsed from its markdown still escalates."""
    write_gate_artifact(project, "nfr", "FAIL")
    ctx = pre_commit_ctx(project)
    _tea_instance(nfr_blocking=True).on_pre_commit(ctx)
    veto = ctx.resolved_veto()
    assert veto is not None and veto.action == "pause" and "nfr=FAIL" in veto.reason


def test_blocking_review_recommendation_block_escalates(project):
    """The test-review gate uses Approve/Block vocabulary; Block maps to FAIL."""
    write_gate_artifact(project, "review", "FAIL")  # writes "Recommendation: Block"
    ctx = pre_commit_ctx(project)
    _tea_instance(review_blocking=True).on_pre_commit(ctx)
    veto = ctx.resolved_veto()
    assert veto is not None and veto.action == "pause" and "review=FAIL" in veto.reason


def test_advisory_gate_never_blocks(project):
    """Default (no *_blocking) is advisory: a FAIL artifact is ignored at commit."""
    write_gate_artifact(project, "trace", "FAIL")
    ctx = pre_commit_ctx(project)
    _tea_instance().on_pre_commit(ctx)  # trace_blocking defaults false
    assert not ctx.vetoed
    # advisory means the artifact is not even parsed -> no breadcrumb recorded.
    assert "tea_gates" not in ctx.shared


def test_missing_artifact_is_fail_open(project):
    """A blocking gate with no artifact on disk never blocks the commit."""
    ctx = pre_commit_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    assert not ctx.vetoed


def test_garbled_artifact_is_fail_open(project):
    """An unparseable gate artifact never wrongly stops a commit."""
    art = project.project / "_bmad-output" / "test-artifacts"
    art.mkdir(parents=True, exist_ok=True)
    (art / "gate-decision.json").write_text("{ this is not json", encoding="utf-8")
    ctx = pre_commit_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    assert not ctx.vetoed


def test_not_evaluated_verdict_is_fail_open(project):
    """A NOT_EVALUATED gate (collection not gate-eligible) is advisory, not blocking."""
    art = project.project / "_bmad-output" / "test-artifacts"
    art.mkdir(parents=True, exist_ok=True)
    (art / "gate-decision.json").write_text(
        json.dumps({"gate_status": "NOT_EVALUATED"}), encoding="utf-8"
    )
    ctx = pre_commit_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    assert not ctx.vetoed


def test_generation_steps_are_never_gate_enforced(project):
    """Generation steps (td/atdd/automate) expose no *_blocking flag; even if an
    operator sets one and a failing artifact exists, no gate is enforced."""
    write_gate_artifact(project, "trace", "FAIL")
    ctx = pre_commit_ctx(project)
    _tea_instance(td_blocking=True, atdd_blocking=True, automate_blocking=True).on_pre_commit(ctx)
    assert not ctx.vetoed


# ================================================== gate enforcement (engine)


def test_blocking_gate_escalates_at_commit(project, monkeypatch):
    """End-to-end: flipping trace_blocking=true against a FAIL gate escalates the
    story (pause) at commit instead of committing it."""
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy(trace_blocking=True)
    reg = PluginRegistry.build(project.project, policy)

    captured: list = []
    script = [
        dev_effect(project, "1-1-a"),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd
        workflow_effect(captured),  # automate
        review_effect(project, "1-1-a", clean=True),
        gate_session(project, "trace", "FAIL", captured),  # writes its report fresh
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1
    assert summary.done == 0


def test_advisory_default_commits_despite_failing_gate(project, monkeypatch):
    """End-to-end: with gates left advisory (default), a FAIL artifact does not
    stop the commit — the story lands."""
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    write_gate_artifact(project, "trace", "FAIL")
    policy = tea_policy()  # all gates advisory
    reg = PluginRegistry.build(project.project, policy)

    captured: list = []
    script = [
        dev_effect(project, "1-1-a"),
        workflow_effect(captured),  # td
        workflow_effect(captured),  # atdd
        workflow_effect(captured),  # automate
        review_effect(project, "1-1-a", clean=True),
        workflow_effect(captured),  # trace
        workflow_effect(captured),  # nfr
        workflow_effect(captured),  # review
    ]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.done == 1 and not summary.paused


def install_current_tea(project):
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text('[modules.tea]\ntest_artifacts = "default-reports"\n', encoding="utf-8")
    custom = config.parent / "custom"
    custom.mkdir(exist_ok=True)
    (custom / "config.toml").write_text(
        '[modules.tea]\ntest_artifacts = "team-reports"\n', encoding="utf-8"
    )
    (custom / "config.user.toml").write_text(
        '[modules.tea]\ntest_artifacts = "{project-root}/current-reports"\n', encoding="utf-8"
    )
    return project.project / "current-reports"


def write_report(artifacts, filename, content):
    report = artifacts / filename
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(content, encoding="utf-8")


def test_current_install_to_blocking_trace(project):
    artifacts = install_current_tea(project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy(
        td_enabled=False,
        atdd_enabled=False,
        automate_enabled=False,
        nfr_enabled=False,
        review_enabled=False,
        trace_blocking=True,
    )
    reg = PluginRegistry.build(project.project, policy)

    def trace_session(spec):
        assert "bmad-tea-trace" in spec.prompt
        assert "spec-1-1-a.md" in spec.prompt
        write_report(
            artifacts, "trace/gate-decision-story-spec-1-1-a.json", '{"gate_status":"FAIL"}'
        )
        return workflow_effect([])(spec)

    script = [dev_effect(project, "1-1-a", followup_review=False), trace_session]
    engine = make_engine(project, script, reg, policy)
    summary = engine.run()

    assert summary.paused and summary.escalated == 1
    assert engine.state.plugin_shared["tea_gates"] == {
        "1-1-a": {
            "trace": {
                "verdict": "FAIL",
                "outcome": "read",  # the engine stamped the gate visit
                "report": "current-reports/trace/gate-decision-story-spec-1-1-a.json",
            }
        }
    }


@pytest.mark.parametrize(
    "gate,filename,content,verdict",
    [
        ("trace", "trace/e2e-trace-summary-story-1-1-a.json", '{"gate_status":"FAIL"}', "FAIL"),
        ("trace", "trace/traceability-matrix-story-1-1-a.md", "## Gate Decision: FAIL", "FAIL"),
        (
            "nfr",
            "nfr/nfr-assessment-story-1-1-a.md",
            "**Overall Status:** PASS\n**Gate Status:** CONCERNS ⚠️",
            "CONCERNS",
        ),
        ("review", "test-review/test-review-story-1-1-a.md", "**Recommendation**: Block", "FAIL"),
    ],
)
def test_current_scoped_verdict_wins_over_flat_report(project, gate, filename, content, verdict):
    install_tea(project)
    artifacts = install_current_tea(project)
    flat_name = Path(filename).name.replace("-story-1-1-a", "")
    flat_pass = {
        "trace": (
            '{"gate_status":"PASS"}' if flat_name.endswith(".json") else "## Gate Decision: PASS"
        ),
        "nfr": "**Overall Status:** PASS",
        "review": "**Recommendation**: Approve",
    }[gate]
    write_report(artifacts, flat_name, flat_pass)
    write_report(artifacts, filename, content)
    ctx = pre_commit_ctx(project)
    _tea_instance(**{f"{gate}_blocking": True}).on_pre_commit(ctx)

    assert ctx.resolved_veto().action == "pause"
    record = ctx.shared["tea_gates"]["1-1-a"][gate]
    assert record["verdict"] == verdict
    assert record["report"] == f"current-reports/{filename}"


def test_disabled_gate_ignores_existing_report(project):
    artifacts = install_current_tea(project)
    write_report(artifacts, "trace/gate-decision-story-1-1-a.json", '{"gate_status":"FAIL"}')
    ctx = pre_commit_ctx(project)
    _tea_instance(trace_blocking=True, trace_enabled=False).on_pre_commit(ctx)

    assert not ctx.vetoed
    assert "tea_gates" not in ctx.shared


@pytest.mark.parametrize(
    "ref,entry,folder,epic_id,scope",
    [
        ("1.2", "2", "epic-checkout", "1", "shop--e1-s2"),
        ("CC2", "CC2", "epic-loyalty", "", "shop--epic-loyalty-sCC2"),
        ("6a", "6a", "initiative-shop", "", "shop--s6a"),
        ("story-coupon.md", "", "backlog", "", "backlog--story-coupon"),
    ],
)
def test_ticket_scope_uses_bound_container(project, ref, entry, folder, epic_id, scope):
    artifacts = install_current_tea(project)
    write_report(artifacts, f"trace/gate-decision-story-{scope}.json", '{"decision":"FAIL"}')
    ticket = TicketBinding(
        ref=ref,
        id=entry,
        epic_slug=folder,
        epic_id=epic_id,
        title="Ticket",
        plan="",
        risk="",
        refined=False,
        plan_checkpoint=False,
        done_checkpoint=False,
        hitl=False,
    )
    ctx = pre_commit_ctx(project, ticket=ticket, initiative="initiative-shop")
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert ctx.shared["tea_gates"]["1-1-a"]["trace"]["verdict"] == "FAIL"
    assert ctx.resolved_veto().action == "pause"


# ================================================== unit identity + stamp (S2)


def _tea_module():
    path = os.path.join(get_plugin("tea").scripts_dir, "tea_plugin.py")
    spec = importlib.util.spec_from_file_location("tea_plugin_run_key", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _binding(ref, entry, folder, epic_id=""):
    return TicketBinding(
        ref=ref,
        id=entry,
        epic_slug=folder,
        epic_id=epic_id,
        title="Ticket",
        plan="",
        risk="",
        refined=False,
        plan_checkpoint=False,
        done_checkpoint=False,
        hitl=False,
    )


@pytest.mark.parametrize(
    "fields,key",
    [
        pytest.param(
            {"spec_file": str(Path("_bmad-output") / "impl" / "spec-1-1-a.md")},
            "story-spec-1-1-a",
            id="v6-spec-stem",
        ),
        pytest.param({"story_key": "1.2"}, "story-1-2", id="story-without-spec-dotted"),
        pytest.param(
            {"ticket": _binding("1.2", "2", "epic-checkout", "1"), "initiative": "initiative-shop"},
            "story-shop--e1-s2",
            id="epic-numbered",
        ),
        pytest.param(
            {"ticket": _binding("CC2", "CC2", "epic-loyalty"), "initiative": "initiative-shop"},
            "story-shop--epic-loyalty-sCC2",
            id="epic-unnumbered",
        ),
        pytest.param(
            # the key comes from the entry's own folder, never the run's initiative
            {"ticket": _binding("6a", "6a", "initiative-mall"), "initiative": "initiative-shop"},
            "story-mall--s6a",
            id="initiative-entry-from-folder",
        ),
        pytest.param(
            {"ticket": _binding("6a", "6a", "initiative-mall"), "initiative": None},
            "story-mall--s6a",
            id="initiative-entry-without-run-initiative",
        ),
        pytest.param(
            {"ticket": _binding("story-coupon.md", "", "backlog")},
            "story-backlog--story-coupon",
            id="backlog",
        ),
        pytest.param({"sweep_bundle": True, "story_key": "dw-thing"}, "system", id="sweep"),
        pytest.param(
            {"ticket": _binding("1.2", "2", "epic-checkout", "1"), "initiative": None},
            None,
            id="epic-without-initiative",
        ),
        pytest.param(
            {"ticket": _binding("9.1", "1", "archive"), "initiative": "initiative-shop"},
            None,
            id="unknown-slug",
        ),
        pytest.param({"story_key": "1/2"}, None, id="separator-slash"),
        pytest.param({"story_key": "1\\2"}, None, id="separator-backslash"),
        pytest.param(
            {
                "ticket": _binding("1.2", "a/b", "epic-checkout", "1"),
                "initiative": "initiative-shop",
            },
            None,
            id="separator-in-ticket-id",
        ),
    ],
)
def test_run_key_table(fields, key):
    from bmad_loop.plugins.context import HookContext

    fields = {"story_key": "1-1-a", **fields}
    assert _tea_module()._run_key(HookContext("pre_commit", **fields)) == key


def _six_prompts(captured) -> dict[str, str]:
    by_name = {}
    for spec in captured:
        name = spec.task_id.rsplit("tea.", 1)[1].rsplit("-", 1)[0]
        by_name[name] = spec.prompt
    assert sorted(by_name) == sorted(DEV_STEPS + REVIEW_STEPS)
    return by_name


def _assert_unit_ref_in_all_six(captured, unit_ref):
    for name, prompt in _six_prompts(captured).items():
        assert f"for `{unit_ref}`." in prompt, name
        assert "use it as the explicit story target" in prompt, name
        assert "{unit_ref}" not in prompt and "{story_key}" not in prompt, name


def test_unit_ref_renders_in_all_six_tea_prompts_for_a_story(project, monkeypatch):
    """Every TEA workflow of one story names it the same way — its anchored spec
    path — so td/atdd/automate and the gates resolve one TeA run key.
    Ablation: give td/atdd/automate `{story_key}` again and this FAILS."""
    from bmad_loop.runs import task_spec_path

    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)
    captured: list = []
    script = [
        dev_effect(project, "1-1-a"),
        *(workflow_effect(captured) for _ in DEV_STEPS),
        review_effect(project, "1-1-a", clean=True),
        *(workflow_effect(captured) for _ in REVIEW_STEPS),
    ]
    engine = make_engine(project, script, reg, policy)
    assert engine.run().done == 1

    task = engine.state.tasks["1-1-a"]
    spec = str(task_spec_path(task, engine.state))
    assert PurePosixPath(Path(spec).as_posix()).name == "spec-1-1-a.md"
    _assert_unit_ref_in_all_six(captured, spec)


def _sweep_run(project, monkeypatch, captured, spy=None):
    install_tea(project)
    monkeypatch.chdir(project.project)
    write_ledger(project, {"DW-1": "open"})
    policy = tea_policy()
    reg = PluginRegistry.build(project.project, policy)

    from conftest import triage_effect

    plan = {
        "workflow": "deferred-sweep-triage",
        "open_ids": ["DW-1"],
        "already_resolved": [],
        "bundles": [{"name": "thing", "dw_ids": ["DW-1"], "intent": "fix it"}],
        "blocked": [],
        "skip": [],
        "decisions": [],
        "escalations": [],
    }
    script = [
        triage_effect(plan),
        bundle_dev_effect(project, "thing", ["DW-1"]),
        *(workflow_effect(captured) for _ in DEV_STEPS),
        bundle_review_effect(project, "thing"),
        *(workflow_effect(captured) for _ in REVIEW_STEPS),
    ]
    engine = make_sweep(project, script, reg, policy)
    if spy is not None:
        spy(engine)
    assert not engine.run().paused
    return engine


def _capture_contexts(engine, seen: list, stage: str = "pre_commit"):
    """Record every real HookContext the engine builds for ``stage``."""
    real = engine._make_context

    def spy(st, task, **fields):
        ctx = real(st, task, **fields)
        if st == stage:
            seen.append(ctx)
        return ctx

    engine._make_context = spy


def test_unit_ref_renders_in_all_six_tea_prompts_for_a_sweep(project, monkeypatch):
    """A sweep bundle is named by its bundle key in all six prompts, never by the
    spec its dev session wrote. Ablation: route a sweep with a spec to the spec
    path in `Engine._unit_ref` and this FAILS."""
    captured: list = []
    engine = _sweep_run(project, monkeypatch, captured)
    assert engine.state.tasks["dw-thing"].spec_file  # a spec exists, yet is not named
    _assert_unit_ref_in_all_six(captured, "dw-thing")


def test_pre_commit_ctx_marks_sweep_bundle(project, monkeypatch):
    """The sweep's pre_commit context says it is a bundle (TEA keys it `system`)
    and carries the persisted gate stamp. Ablation: drop `sweep_bundle=` from
    `Engine._make_context` and this FAILS."""
    seen: list = []
    engine = _sweep_run(project, monkeypatch, [], lambda e: _capture_contexts(e, seen))
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx.sweep_bundle is True
    assert ctx.story_key == "dw-thing"
    assert ctx.ticket is None and ctx.initiative is None  # a v6 sandbox run
    assert ctx.gate_started_at == engine.state.tasks["dw-thing"].gate_started_at > 0


def test_gate_started_at_stamped_before_gate_workflows(project, monkeypatch):
    """`Engine._commit` stamps `gate_started_at` before any pre_commit_gate session
    runs, the COMMITTING save persists it, and the pre_commit context carries it,
    so a report a gate session writes is never older than the stamp.
    Ablation: move the stamp after `_run_workflows("pre_commit_gate", ...)` and
    the stamp postdates the report — this FAILS."""
    import time

    install_tea(project)
    monkeypatch.chdir(project.project)
    write_sprint(project, {"epic-1": "backlog", "1-1-a": "ready-for-dev"})
    policy = tea_policy(
        td_enabled=False,
        atdd_enabled=False,
        automate_enabled=False,
        nfr_enabled=False,
        review_enabled=False,
    )
    reg = PluginRegistry.build(project.project, policy)
    report = project.project / "trace-report.md"
    seen_by_session: list = []

    def trace_session(spec):
        seen_by_session.append(engine.state.tasks["1-1-a"].gate_started_at)
        # a margin past any coarse filesystem clock, so mtime >= stamp is exact
        time.sleep(0.05)
        report.write_text("report\n", encoding="utf-8")
        return workflow_effect([])(spec)

    before = time.time()
    engine = make_engine(
        project, [dev_effect(project, "1-1-a", followup_review=False), trace_session], reg, policy
    )
    persisted: list = []
    finalize = engine._finalize_commit_phase

    def at_committing(task):
        persisted.append(load_state(engine.run_dir).tasks["1-1-a"].gate_started_at)
        return finalize(task)

    engine._finalize_commit_phase = at_committing
    seen: list = []
    _capture_contexts(engine, seen)
    assert engine.run().done == 1

    stamp = engine.state.tasks["1-1-a"].gate_started_at
    assert before <= stamp <= report.stat().st_mtime
    assert seen_by_session == [stamp]  # already stamped when the gate session ran
    assert persisted == [stamp]  # the COMMITTING save carries it
    assert [c.gate_started_at for c in seen] == [stamp]
    assert seen[0].sweep_bundle is False


# ============================================== fresh-only report selection
# Only a report written during this gate visit (mtime >= gate_started_at, less
# FRESH_SLACK_S) counts. Candidates per gate: the unit's scoped reports, then the
# `system` scoped reports, then the flat legacy reports, whatever the config format.

GATE_T = 1_700_000_000.0  # a fixed gate stamp; mtimes are set relative to it
FRESH = GATE_T + 5
STALE = GATE_T - 60

FAIL_REPORT = {
    "trace": ("gate-decision.json", '{"gate_status":"FAIL"}'),
    "nfr": ("nfr-assessment.md", "**Gate Status:** FAIL"),
    "review": ("test-review.md", "**Recommendation**: Block"),
}


def stamped_ctx(project, **fields):
    return pre_commit_ctx(project, gate_started_at=GATE_T, **fields)


def write_at(artifacts, filename, content, mtime):
    write_report(artifacts, filename, content)
    os.utime(artifacts / filename, (mtime, mtime))


def scoped_name(gate, key):
    name, _ = FAIL_REPORT[gate]
    stem, suffix = os.path.splitext(name)
    folder = {"trace": "trace", "nfr": "nfr", "review": "test-review"}[gate]
    return f"{folder}/{stem}-{key}{suffix}"


@pytest.mark.parametrize("scoped,flat,vetoed", [("FAIL", "PASS", True), ("PASS", "FAIL", False)])
def test_fresh_scoped_beats_fresh_flat(project, scoped, flat, vetoed):
    """Both reports are fresh: the unit's scoped report decides. Ablation: probe the
    flat reports before the scoped ones and this FAILS."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "gate-decision.json", f'{{"gate_status":"{flat}"}}', FRESH)
    write_at(
        artifacts, "trace/gate-decision-story-1-1-a.json", f'{{"gate_status":"{scoped}"}}', FRESH
    )
    ctx = stamped_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert ctx.vetoed is vetoed
    assert ctx.shared["tea_gates"]["1-1-a"]["trace"] == {
        "verdict": scoped,
        "outcome": "read",
        "report": "current-reports/trace/gate-decision-story-1-1-a.json",
    }


def test_stale_same_unit_scoped_is_ignored(project):
    """A FAIL the same unit's earlier attempt left behind (or a committed report)
    predates this gate visit: it is stale and never blocks. Ablation: drop the mtime
    check in `_gate_verdict` and this FAILS."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "trace/gate-decision-story-1-1-a.json", '{"gate_status":"FAIL"}', STALE)
    ctx = stamped_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert not ctx.vetoed
    assert ctx.shared["tea_gates"]["1-1-a"]["trace"] == {
        "verdict": None,
        "outcome": "stale",
        "report": None,
    }


def test_fresh_report_within_slack_counts(project):
    """A report up to FRESH_SLACK_S older than the stamp (coarse FAT/SMB mtimes)
    still counts; one just past the slack does not."""
    mod = _tea_module()
    artifacts = install_current_tea(project)
    name = "trace/gate-decision-story-1-1-a.json"
    write_at(artifacts, name, '{"gate_status":"FAIL"}', GATE_T - mod.FRESH_SLACK_S)
    ctx = stamped_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    assert ctx.vetoed

    write_at(artifacts, name, '{"gate_status":"FAIL"}', GATE_T - mod.FRESH_SLACK_S - 1)
    ctx = stamped_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)
    assert not ctx.vetoed


def test_fresh_flat_enforced_with_central_toml(project):
    """A BMAD 6.8 install has `[modules.tea]` in central TOML yet still runs the
    classic `bmad-testarch-*` skills, which write flat reports. The config format
    must not hide them: a fresh flat FAIL escalates."""
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(
        '[modules.tea]\ntest_artifacts = "{project-root}/_bmad-output/test-artifacts"\n',
        encoding="utf-8",
    )
    artifacts = project.project / "_bmad-output" / "test-artifacts"
    write_at(artifacts, "gate-decision.json", '{"gate_status":"FAIL"}', FRESH)
    write_at(artifacts, "traceability-matrix.md", "## Gate Decision: FAIL\n", FRESH)
    ctx = stamped_ctx(project)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    veto = ctx.resolved_veto()
    assert veto is not None and veto.action == "pause" and "trace=FAIL" in veto.reason
    assert ctx.shared["tea_gates"]["1-1-a"]["trace"] == {
        "verdict": "FAIL",
        "outcome": "read",
        "report": "_bmad-output/test-artifacts/gate-decision.json",
    }


def test_sweep_reads_fresh_system_report(project):
    """A sweep bundle has no story, so TeA keys its gate runs `system`: a fresh
    `system` FAIL escalates the bundle. Ablation: drop the `system` candidates from
    `_candidates` and this FAILS."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "trace/gate-decision-system.json", '{"gate_status":"FAIL"}', FRESH)
    ctx = stamped_ctx(project, sweep_bundle=True, story_key="dw-thing")
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert ctx.resolved_veto().action == "pause"
    assert ctx.shared["tea_gates"] == {
        "dw-thing": {
            "trace": {
                "verdict": "FAIL",
                "outcome": "read",
                "report": "current-reports/trace/gate-decision-system.json",
            }
        }
    }


def test_story_falls_back_to_fresh_system_report(project):
    """TeA writes `system` when a run could not resolve its story target; a fresh
    one stands in for the story's missing scoped report."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "nfr/nfr-assessment-system.md", "**Gate Status:** CONCERNS", FRESH)
    ctx = stamped_ctx(project)
    _tea_instance(nfr_blocking=True).on_pre_commit(ctx)

    assert ctx.resolved_veto().action == "pause"
    record = ctx.shared["tea_gates"]["1-1-a"]["nfr"]
    assert record["verdict"] == "CONCERNS"
    assert record["report"] == "current-reports/nfr/nfr-assessment-system.md"


@pytest.mark.parametrize("gate", ["trace", "nfr", "review"])
def test_other_unit_fresh_scoped_never_read(project, gate):
    """Another unit's report, however fresh, never decides this unit's gate."""
    artifacts = install_current_tea(project)
    _, content = FAIL_REPORT[gate]
    write_at(artifacts, scoped_name(gate, "story-1-2-other"), content, FRESH)
    ctx = stamped_ctx(project)
    _tea_instance(**{f"{gate}_blocking": True}).on_pre_commit(ctx)

    assert not ctx.vetoed
    assert ctx.shared["tea_gates"]["1-1-a"][gate]["outcome"] == "missing"


def test_unstamped_accepts_old_report(project):
    """A COMMITTING resume of a run from before the gate stamp has no stamp: every
    report counts regardless of age (the earlier behavior), recorded `unstamped`."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "trace/gate-decision-story-1-1-a.json", '{"gate_status":"FAIL"}', STALE)
    ctx = pre_commit_ctx(project)  # gate_started_at None
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert ctx.resolved_veto().action == "pause"
    assert ctx.shared["tea_gates"]["1-1-a"]["trace"]["outcome"] == "unstamped"


@pytest.mark.parametrize(
    "files,fields,outcome",
    [
        ({}, {}, "missing"),
        ({"trace/gate-decision-story-1-1-a.json": ('{"gate_status":"FAIL"}', STALE)}, {}, "stale"),
        ({"trace/gate-decision-story-1-1-a.json": ("{ not json", FRESH)}, {}, "unparseable"),
        (
            {"trace/gate-decision-story-1-1-a.json": ('{"gate_status":"NOT_EVALUATED"}', FRESH)},
            {},
            "not_evaluated",
        ),
        ({"gate-decision.json": ('{"gate_status":"FAIL"}', STALE)}, {"unkeyed": True}, "no_scope"),
    ],
)
def test_gate_outcome_never_blocks(project, files, fields, outcome):
    """Every outcome but a read verdict is fail-open, and is still recorded."""
    artifacts = install_current_tea(project)
    for name, (content, mtime) in files.items():
        write_at(artifacts, name, content, mtime)
    extra = {}
    if fields.get("unkeyed"):  # a ticket in a folder TeA has no key for
        extra = {"ticket": _binding("x", "1", "elsewhere")}
    ctx = stamped_ctx(project, **extra)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert not ctx.vetoed
    record = ctx.shared["tea_gates"]["1-1-a"]["trace"]
    assert record["outcome"] == outcome
    assert record["verdict"] == ("NOT_EVALUATED" if outcome == "not_evaluated" else None)


# ================================================ visibility (plugin notes)


@pytest.mark.parametrize(
    "files,fields,outcome,verdict,report",
    [
        (
            {"trace/gate-decision-story-1-1-a.json": ('{"gate_status":"FAIL"}', FRESH)},
            {},
            "read",
            "FAIL",
            "current-reports/trace/gate-decision-story-1-1-a.json",
        ),
        ({}, {}, "missing", None, None),
        (
            {"trace/gate-decision-story-1-1-a.json": ('{"gate_status":"FAIL"}', STALE)},
            {},
            "stale",
            None,
            None,
        ),
        (
            {"trace/gate-decision-story-1-1-a.json": ('{"gate_status":"NOT_EVALUATED"}', FRESH)},
            {},
            "not_evaluated",
            "NOT_EVALUATED",
            "current-reports/trace/gate-decision-story-1-1-a.json",
        ),
        (
            {"gate-decision.json": ('{"gate_status":"FAIL"}', STALE)},
            {"unkeyed": True},
            "no_scope",
            None,
            None,
        ),
    ],
)
def test_each_blocking_gate_outcome_is_noted(project, files, fields, outcome, verdict, report):
    """Every blocking gate leaves one note naming its outcome, so a gate that
    failed open is visible in the journal, not only one that blocked. A
    non-blocking gate leaves none. Ablation: drop the `ctx.note` in the gate loop
    and this FAILS."""
    artifacts = install_current_tea(project)
    for name, (content, mtime) in files.items():
        write_at(artifacts, name, content, mtime)
    extra = {}
    if fields.get("unkeyed"):  # a ticket in a folder TeA has no key for
        extra = {"ticket": _binding("x", "1", "elsewhere")}
    ctx = stamped_ctx(project, **extra)
    _tea_instance(trace_blocking=True).on_pre_commit(ctx)

    assert [(n.code, n.detail) for n in ctx.notes] == [
        (f"tea.trace.{outcome}", f"verdict={verdict or '-'} report={report or '-'}")
    ]


def _tea_bus(journal, **settings):
    """The bundled TEA plugin behind a real ``HookBus``, so a raised hook would be
    isolated (and the plugin disabled) exactly as in a run."""
    from bmad_loop.plugins import HookBus
    from bmad_loop.plugins.model import LoadedPlugin

    tea = _tea_instance(**settings)
    return HookBus(PluginRegistry([LoadedPlugin(manifest=tea.manifest, instance=tea)]), journal)


def test_config_fault_pauses_and_plugin_stays_enabled(project):
    """A TEA config that cannot be read on a blocking gate pauses the unit and
    notes `tea.config.unreadable` instead of raising — a raise would make the bus
    disable TEA for the rest of the run, leaving every later gate unenforced. Once
    the file is fixed, the next visit still enforces a FAIL. Ablation: drop the
    config-fault `except` in `on_pre_commit` and this FAILS."""

    class _Journal:
        def __init__(self):
            self.entries: list[dict] = []

        def append(self, kind, **fields):
            self.entries.append({"kind": kind, **fields})

    journal = _Journal()
    bus = _tea_bus(journal, trace_blocking=True)
    config = project.project / "_bmad" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("[modules.tea\ntest_artifacts = \n", encoding="utf-8")

    first = stamped_ctx(project)
    bus.emit("pre_commit", first)
    veto = first.resolved_veto()
    assert veto is not None and veto.action == "pause" and veto.plugin_id == "tea"
    assert veto.reason.startswith("TEA config unreadable: ")
    kinds = [e["kind"] for e in journal.entries]
    assert "plugin-error" not in kinds
    assert [(e["plugin"], e["code"]) for e in journal.entries if e["kind"] == "plugin-note"] == [
        ("tea", "tea.config.unreadable")
    ]

    artifacts = install_current_tea(project)
    write_at(artifacts, "trace/gate-decision-story-1-1-a.json", '{"gate_status":"FAIL"}', FRESH)
    journal.entries.clear()
    second = stamped_ctx(project)
    bus.emit("pre_commit", second)
    veto = second.resolved_veto()
    assert veto is not None and veto.action == "pause" and "trace=FAIL" in veto.reason
    assert [e["code"] for e in journal.entries if e["kind"] == "plugin-note"] == ["tea.trace.read"]


def test_breadcrumb_is_per_unit_and_records_outcomes(project):
    """Each unit's blocking gates land under its own story key (never merged across
    units), with an entry for every blocking gate, not only those with a verdict."""
    artifacts = install_current_tea(project)
    write_at(artifacts, "trace/gate-decision-story-1-1-a.json", '{"gate_status":"FAIL"}', FRESH)
    write_at(artifacts, "trace/gate-decision-story-1-2-b.json", '{"gate_status":"PASS"}', FRESH)
    shared: dict = {}
    plugin = _tea_instance(trace_blocking=True, nfr_blocking=True)
    first = stamped_ctx(project, shared=shared)
    plugin.on_pre_commit(first)
    second = stamped_ctx(project, shared=shared, story_key="1-2-b")
    plugin.on_pre_commit(second)

    missing = {"verdict": None, "outcome": "missing", "report": None}
    assert shared["tea_gates"] == {
        "1-1-a": {
            "trace": {
                "verdict": "FAIL",
                "outcome": "read",
                "report": "current-reports/trace/gate-decision-story-1-1-a.json",
            },
            "nfr": missing,
        },
        "1-2-b": {
            "trace": {
                "verdict": "PASS",
                "outcome": "read",
                "report": "current-reports/trace/gate-decision-story-1-2-b.json",
            },
            "nfr": missing,
        },
    }
    assert first.vetoed and not second.vetoed


@pytest.mark.parametrize(
    "kind,text,verdict",
    [
        ("md_trace", "- **Gate Decision:** FAIL", "FAIL"),
        ("md_trace", "* **Gate Decision:** PASS", "PASS"),
        ("md_trace", "### GATE DECISION: WAIVED", "WAIVED"),
        ("md_nfr", "> **Gate Status:** CONCERNS", "CONCERNS"),
        ("md_nfr", "**Gate Status:** CONCERNS | P1 72%", "CONCERNS"),
        ("md_nfr", "**Overall Status:** ⚠️ CONCERNS (2/4 criteria met)", "CONCERNS"),
        ("md_review", "**Recommendation**: Approve with Comments", "PASS"),
        ("md_review", "**Recommendation**: Request Changes", "CONCERNS"),
        ("md_review", "**Recommendation**: Blocked", "FAIL"),
        ("md_review", "**Recommendation**: Block", "FAIL"),
        ("md_review", "**Recommendation**: [Approve / Block]", None),
        ("md_trace", "**Gate Decision:** {PASS | FAIL}", None),
        ("md_nfr", "| **Gate Status** | FAIL |", None),
        ("md_trace", "# Traceability Matrix & Gate Decision - Password reset", None),
    ],
)
def test_markdown_verdict_parsing(kind, text, verdict):
    assert _tea_module()._markdown_verdict(text, kind) == verdict
