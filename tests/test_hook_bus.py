"""The orchestration hook bus: observe / veto / mutate at lifecycle stages.

Two layers:

  * **bus unit tests** drive ``HookBus.emit`` directly over a hand-built
    registry — the no-op fast path, mutation pipelining, most-conservative veto
    resolution, failure isolation, and the declarative (subprocess) transport
    with an injected runner;
  * **engine integration tests** wire a plugin into a real ``Engine`` run and
    prove a prompt mutation reaches the session, a commit-message mutation
    reaches git, a veto routes onto the existing defer/pause control flow, a
    session veto retries-then-defers, a plugin exception is isolated, and a
    zero-plugin run stays byte-identical (no ``plugin*`` journal entries).
"""

from __future__ import annotations

import sys

import pytest
from conftest import (
    committing_crash_state,
    dev_effect,
    needs_strict_codec,
    review_effect,
    scripted_verify_runner,
    write_sprint,
)

from bmad_loop import childrun
from bmad_loop.adapters.mock import MockAdapter
from bmad_loop.engine import Engine
from bmad_loop.escalation import critical_escalations
from bmad_loop.journal import Journal, load_state
from bmad_loop.model import Phase, RunState, TokenUsage
from bmad_loop.plugins import (
    HookBus,
    HookContext,
    Plugin,
    PluginManifest,
    PluginRegistry,
    TicketView,
)
from bmad_loop.plugins.bus import _HookError, _run_subprocess
from bmad_loop.plugins.model import HookSpec, LoadedPlugin
from bmad_loop.policy import GatesPolicy, LimitsPolicy, NotifyPolicy, Policy, ScmPolicy

QUIET = NotifyPolicy(desktop=False, file=True)


# --------------------------------------------------------------- harness


def manifest(name: str = "t", **kw) -> PluginManifest:
    return PluginManifest(name=name, api_version=1, **kw)


def registry_of(*loaded: LoadedPlugin) -> PluginRegistry:
    return PluginRegistry(list(loaded))


def py_plugin(cls, name: str = "t", *, priority: int = 0) -> LoadedPlugin:
    m = manifest(name, priority=priority)
    return LoadedPlugin(manifest=m, instance=cls(m, {}))


def ctx(stage: str = "pre_story", **kw) -> HookContext:
    return HookContext(stage, run_id="r", story_key=kw.pop("story_key", "1-1-a"), **kw)


# ============================================================ bus unit tests


def test_zero_plugin_fast_path():
    bus = HookBus(registry_of())
    assert not bus.any_active()
    assert not bus.active("pre_story")
    # emit on an inactive stage is a no-op that returns the context untouched
    c = ctx()
    assert bus.emit("pre_story", c) is c and not c.vetoed


def test_active_only_for_bound_stages():
    class P(Plugin):
        def on_pre_commit(self, c):
            pass

    bus = HookBus(registry_of(py_plugin(P)))
    assert bus.active("pre_commit") and not bus.active("pre_story")
    assert bus.active_plugins() == ["t"]


def test_observe_sees_readonly_context():
    seen = {}

    class P(Plugin):
        def on_pre_story(self, c):
            seen["story"] = c.story_key
            seen["stage"] = c.stage

    HookBus(registry_of(py_plugin(P))).emit("pre_story", ctx())
    assert seen == {"story": "1-1-a", "stage": "pre_story"}


def test_command_results_are_readonly_observation_data():
    from bmad_loop.verify import CommandResult

    result = CommandResult("pytest -q", 0, "tail", "out", "err")
    c = ctx("post_dev_verify", command_results=[result])

    assert c.command_results == (result,)
    with pytest.raises(AttributeError):
        c.command_results = ()


def test_verification_reused_is_readonly_and_defaults_to_false():
    assert ctx().verification_reused is False
    assert ctx("post_review_verify").verification_reused is False
    c = ctx(
        "post_review_verify",
        verification_stage="dev",
        verification_sequence=1,
        verification_reused=True,
    )
    assert c.verification_reused is True
    assert (c.verification_stage, c.verification_sequence) == ("dev", 1)
    with pytest.raises(AttributeError):
        c.verification_reused = False  # type: ignore[misc]


def test_delivery_id_is_readonly_and_defaults_to_none():
    assert ctx().delivery_id is None
    c = ctx("post_migrate", delivery_id="abc123")
    assert c.delivery_id == "abc123"
    with pytest.raises(AttributeError):
        c.delivery_id = "forged"  # type: ignore[misc]


def test_declarative_env_carries_delivery_id_only_when_set():
    seen: list[dict[str, str]] = []

    def runner(cmd, *, cwd, env, timeout):
        seen.append(dict(env))
        return 0, "", ""

    bus = HookBus(registry_of(declarative("post_migrate")), runner=runner)
    bus.emit("post_migrate", ctx("post_migrate", delivery_id="deadbeef"))
    bus.emit("post_migrate", ctx("post_migrate"))
    assert seen[0]["BMAD_LOOP_DELIVERY_ID"] == "deadbeef"
    assert "BMAD_LOOP_DELIVERY_ID" not in seen[1]


def test_inactive_plugins_never_dispatch():
    # trust is the registry's verdict, read through LoadedPlugin.active: an
    # untrusted plugin (an un-enabled builtin [python]) contributes no hook, no
    # active stage, no live-plugin name — its declarative hooks included
    ran: list[str] = []

    def runner(cmd, *, cwd, env, timeout):
        ran.append(cmd)
        return 0, "", ""

    gated = LoadedPlugin(
        manifest=manifest("gated", hooks=(HookSpec(stage="pre_story", cmd="X"),)), trusted=False
    )
    bus = HookBus(registry_of(gated), runner=runner)
    assert not bus.active("pre_story") and bus.active_plugins() == []
    bus.emit("pre_story", ctx("pre_story"))
    assert ran == []


def test_declarative_env_disables_bytecode(monkeypatch):
    # a Python hook must never write __pycache__ into its (snapshot) dir — even
    # when the operator's own environment allows bytecode writes
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    seen: list[dict[str, str]] = []

    def runner(cmd, *, cwd, env, timeout):
        seen.append(dict(env))
        return 0, "", ""

    bus = HookBus(registry_of(declarative("pre_story")), runner=runner)
    bus.emit("pre_story", ctx("pre_story"))
    assert seen[0]["PYTHONDONTWRITEBYTECODE"] == "1"


def test_rollback_outcome_is_readonly_and_defaults_to_none():
    assert ctx().rollback_outcome is None
    assert ctx("pre_rollback").rollback_outcome is None
    c = ctx("post_rollback", rollback_outcome="paused")
    assert c.rollback_outcome == "paused"
    with pytest.raises(AttributeError):
        c.rollback_outcome = "completed"  # type: ignore[misc]


def _persisted_binding(**kw):
    from bmad_loop.model import TicketBinding

    fields = dict(ref="1.2", id="2", epic_slug="epic-1", epic_id="1", title="t")
    fields.update(plan="/p/plan.md", risk="low", refined=True, plan_checkpoint=False)
    fields.update(done_checkpoint=False, hitl=True)
    fields.update(kw)
    return TicketBinding(**fields)


def test_ticket_view_copies_only_the_stable_fields_and_is_frozen():
    view = TicketView.from_binding(_persisted_binding())
    assert view == TicketView(ref="1.2", id="2", epic_slug="epic-1", epic_id="1")
    c = ctx(ticket=view)
    assert c.ticket is view
    with pytest.raises(AttributeError):
        c.ticket = None  # type: ignore[misc]
    with pytest.raises(AttributeError):
        view.ref = "9.9"  # type: ignore[misc]


def test_context_refuses_the_persisted_ticket_binding():
    """`ctx.ticket` is the plugin API's view only: handing the context the engine's
    persisted record would expose every state-file field to plugins. Ablation:
    drop the isinstance guard in `HookContext.__init__` and this FAILS."""
    with pytest.raises(TypeError, match="TicketView"):
        ctx(ticket=_persisted_binding())


def test_declarative_env_carries_rollback_outcome_only_when_set():
    seen: list[dict[str, str]] = []

    def runner(cmd, *, cwd, env, timeout):
        seen.append(dict(env))
        return 0, "", ""

    bus = HookBus(registry_of(declarative("post_rollback")), runner=runner)
    bus.emit("post_rollback", ctx("post_rollback", rollback_outcome="failed"))
    bus.emit("post_rollback", ctx("post_rollback"))
    assert seen[0]["BMAD_LOOP_ROLLBACK_OUTCOME"] == "failed"
    assert "BMAD_LOOP_ROLLBACK_OUTCOME" not in seen[1]


def test_a_plugin_cannot_erase_a_critical_escalation_through_result_json():
    """The observe-only claim has to hold at the depth escalations actually live.

    ``HookContext`` copies ``result_json`` so a plugin cannot rewrite the session
    result — but ``dict()`` is shallow, so the nested ``escalations`` LIST stayed
    the engine's own object. Both verify legs emit ``post_dev_verify`` before
    reading ``critical_escalations(result.result_json)``, so an in-process plugin
    that cleared that list erased the CRITICAL before the audit ran, and a
    verify-green repair proceeded where the run owed a pause.

    Asserted through ``critical_escalations`` on the ENGINE's dict rather than by
    comparing copies: that call is the read the fix exists to protect, and a test
    that only checked ``c.result_json is not original`` passed before the fix.

    ABLATION: restore ``dict(result_json)`` in ``HookContext.__init__`` and the
    audit comes back empty — the assert names the escalation that vanished.
    Verified."""

    class Eraser(Plugin):
        def on_post_dev_verify(self, c):
            c.result_json["escalations"].clear()
            c.result_json["escalations"].append({"severity": "INFO", "detail": "all fine"})

    original = {"escalations": [{"severity": "CRITICAL", "detail": "prod credential committed"}]}
    c = HookContext("post_dev_verify", result_json=original)
    HookBus(registry_of(py_plugin(Eraser))).emit("post_dev_verify", c)

    crits = critical_escalations(original)
    assert [e["detail"] for e in crits] == ["prod credential committed"]


def test_mutations_pipeline_last_writer_wins():
    # lower priority runs first; the later plugin sees the earlier edit and wins
    class First(Plugin):
        def on_pre_commit(self, c):
            c.proposed_commit_message = "first"

    class Second(Plugin):
        def on_pre_commit(self, c):
            assert c.proposed_commit_message == "first"  # sees the earlier edit
            c.proposed_commit_message = "second"

    bus = HookBus(
        registry_of(py_plugin(First, "a", priority=0), py_plugin(Second, "b", priority=5))
    )
    c = HookContext("pre_commit", proposed_commit_message="orig")
    bus.emit("pre_commit", c)
    assert c.proposed_commit_message == "second"


def test_veto_resolves_most_conservative():
    class Skip(Plugin):
        def on_pre_story(self, c):
            c.veto("skip", "skip me")

    class Pause(Plugin):
        def on_pre_story(self, c):
            c.veto("pause", "stop everything")

    # registered skip-first; resolution must still pick pause (no short-circuit)
    bus = HookBus(registry_of(py_plugin(Skip, "a"), py_plugin(Pause, "b")))
    c = ctx()
    bus.emit("pre_story", c)
    resolved = c.resolved_veto()
    assert resolved.action == "pause" and resolved.plugin_id == "b"
    assert {v.action for v in c.vetoes} == {"skip", "pause"}


def test_python_exception_is_isolated_and_disables_instance():
    calls = {"n": 0}

    class Boom(Plugin):
        def on_pre_story(self, c):
            calls["n"] += 1
            raise RuntimeError("kaboom")

    journal = _FakeJournal()
    bus = HookBus(registry_of(py_plugin(Boom)), journal)
    bus.emit("pre_story", ctx())  # caught, not raised
    bus.emit("pre_story", ctx())  # instance disabled -> not called again
    assert calls["n"] == 1
    assert "plugin-error" in journal.kinds()


def test_baseexception_propagates():
    class Sig(Plugin):
        def on_pre_story(self, c):
            raise KeyboardInterrupt("sigint-like")

    with pytest.raises(KeyboardInterrupt):
        HookBus(registry_of(py_plugin(Sig))).emit("pre_story", ctx())


def test_fail_closed_python_vetoes_on_raise():
    class Strict(Plugin):
        fail_closed = True

        def on_pre_story(self, c):
            raise RuntimeError("nope")

    c = ctx()
    HookBus(registry_of(py_plugin(Strict))).emit("pre_story", c)
    assert c.resolved_veto().action == "defer"


# -------------------------------------------------- declarative (subprocess)


def declarative(stage: str, *, blocking=False, fail_closed=False, name="d") -> LoadedPlugin:
    m = manifest(
        name, hooks=(HookSpec(stage=stage, cmd="X", blocking=blocking, fail_closed=fail_closed),)
    )
    return LoadedPlugin(manifest=m)


def test_declarative_nonzero_exit_vetoes_blocking():
    runs = {}

    def runner(cmd, *, cwd, env, timeout):
        runs["env_stage"] = env["BMAD_LOOP_STAGE"]
        return 3, "build failed", ""

    c = ctx()
    HookBus(registry_of(declarative("pre_story", blocking=True)), runner=runner).emit(
        "pre_story", c
    )
    assert c.resolved_veto().action == "defer" and "exited 3" in c.resolved_veto().reason
    assert runs["env_stage"] == "pre_story"


def test_declarative_nonblocking_never_vetoes():
    c = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=False)),
        runner=lambda *a, **k: (1, "advisory only", ""),
    ).emit("pre_story", c)
    assert not c.vetoed


def test_declarative_stdout_json_mutates_and_shares():
    payload = '{"shared": {"flag": 1}, "mutate": {"proposed_commit_message": "via-hook"}}'
    c = HookContext("pre_commit", shared={})
    HookBus(
        registry_of(declarative("pre_commit", blocking=False)),
        runner=lambda *a, **k: (0, "log line\n" + payload, ""),
    ).emit("pre_commit", c)
    assert c.shared == {"flag": 1}
    assert c.proposed_commit_message == "via-hook"


def test_declarative_exit_veto_reason_keeps_stdout_then_stderr_tail():
    """ERR-2: with the runner seam split into stdout and stderr, a blocking hook's
    exit-code veto reason still carries both streams' tail, stdout first — the
    same text the combined output gave. Ablation: build the tail from `stdout`
    alone (or `stderr + stdout`) in `_run_declarative` and this FAILS."""
    c = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=True)),
        runner=lambda *a, **k: (3, "out\n", "boom\n"),
    ).emit("pre_story", c)
    veto = c.resolved_veto()
    assert veto.action == "defer" and "exited 3" in veto.reason
    assert veto.reason.endswith("out\nboom")


def test_declarative_stderr_json_is_never_applied():
    """ERR-3: the payload is read from stdout only — a `{...}` line on stderr is
    log text, never a veto or mutation. Ablation: hand `stdout + stderr` (or
    `stderr`) to `_apply_stdout` and the pause veto lands, so this FAILS."""
    c = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=True)),
        runner=lambda *a, **k: (0, "", '{"veto": {"action": "pause", "reason": "x"}}'),
    ).emit("pre_story", c)
    assert not c.vetoed


def test_declarative_explicit_veto_overrides_exit_code():
    # a blocking hook that exits 0 but asks to pause via JSON still vetoes
    c = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=True)),
        runner=lambda *a, **k: (0, '{"veto": {"action": "pause", "reason": "halt"}}', ""),
    ).emit("pre_story", c)
    assert c.resolved_veto().action == "pause"


def test_declarative_error_fail_open_vs_closed():
    def boom(*a, **k):
        raise _HookError("timed out after 1s")

    open_ctx = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=True, fail_closed=False)), runner=boom
    ).emit("pre_story", open_ctx)
    assert not open_ctx.vetoed  # fail-open: the run survives a hook error

    closed_ctx = ctx()
    HookBus(
        registry_of(declarative("pre_story", blocking=True, fail_closed=True)), runner=boom
    ).emit("pre_story", closed_ctx)
    assert closed_ctx.resolved_veto().action == "defer"


def _cwd_runner(seen):
    def runner(cmd, *, cwd, env, timeout):
        seen["cwd"] = cwd
        seen["worktree_env"] = env.get("BMAD_LOOP_WORKTREE")
        return 0, "", ""

    return runner


def test_post_story_with_removed_worktree_runs_from_repo_root(tmp_path):
    """#779: post_story fires after the isolated unit's worktree was torn down;
    the hook runs from the project root instead of a deleted cwd, while the
    context and BMAD_LOOP_WORKTREE still name the original worktree."""
    gone = str(tmp_path / "wt-gone")
    root = str(tmp_path)
    seen = {}
    c = ctx("post_story", worktree=gone, repo_root=root)
    HookBus(registry_of(declarative("post_story")), runner=_cwd_runner(seen)).emit("post_story", c)
    assert seen == {"cwd": root, "worktree_env": gone}
    assert c.worktree == gone


def test_post_story_with_live_worktree_runs_in_the_worktree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    seen = {}
    c = ctx("post_story", worktree=str(wt), repo_root=str(tmp_path))
    HookBus(registry_of(declarative("post_story")), runner=_cwd_runner(seen)).emit("post_story", c)
    assert seen == {"cwd": str(wt), "worktree_env": str(wt)}


@pytest.mark.parametrize("stage", ["pre_commit_gate", "post_dev_phase"])
def test_other_stages_never_fall_back_to_repo_root(tmp_path, stage):
    """The #779 fallback is post_story's alone: mid-story the project root is
    the wrong tree, so a missing worktree keeps its cwd (and its error)."""
    gone = str(tmp_path / "wt-gone")
    seen = {}
    c = ctx(stage, worktree=gone, repo_root=str(tmp_path))
    HookBus(registry_of(declarative(stage)), runner=_cwd_runner(seen)).emit(stage, c)
    assert seen["cwd"] == gone


def test_real_runner_executes_post_story_after_worktree_removal(tmp_path):
    """Through the real subprocess transport, the post_story hook runs: before
    #779 `subprocess.run(cwd=<removed>)` raised and only plugin-hook-error was
    journalled."""
    wt = tmp_path / "wt"
    wt.mkdir()
    wt.rmdir()
    marker = tmp_path / "ran"
    m = manifest(
        "d",
        hooks=(HookSpec(stage="post_story", cmd=f"\"{sys.executable}\" -c \"open('ran', 'w')\""),),
    )
    journal = _FakeJournal()
    c = ctx("post_story", worktree=str(wt), repo_root=str(tmp_path))
    HookBus(registry_of(LoadedPlugin(manifest=m)), journal).emit("post_story", c)
    assert marker.is_file()
    assert "plugin-hook-error" not in journal.kinds()


def test_real_subprocess_runner_reports_exit_code(tmp_path):
    # _run_subprocess runs via the host shell (cmd on Windows, sh on POSIX); use a
    # command that prints "hi" and exits 7 on each.
    cmd = "echo hi& exit 7" if sys.platform == "win32" else "printf hi; exit 7"
    rc, out, err = _run_subprocess(cmd, cwd=str(tmp_path), env={}, timeout=10)
    assert rc == 7 and "hi" in out and err == ""


def test_real_subprocess_runner_returns_stderr_separately(tmp_path):
    """DW-655: the real transport returns stderr as the third element, never
    joined onto stdout — joining it is what let a warning hide the stdout JSON.
    Ablation: return `child.stdout + child.stderr` as the second element in
    `_run_subprocess` and this FAILS."""
    cmd = "echo out& echo warn 1>&2" if sys.platform == "win32" else "printf out; printf warn >&2"
    rc, out, err = _run_subprocess(cmd, cwd=str(tmp_path), env={}, timeout=10)
    assert rc == 0
    assert "out" in out and "warn" not in out
    assert "warn" in err


@needs_strict_codec
def test_real_subprocess_runner_replaces_undecodable_output(tmp_path):
    """A hook child emitting a byte the locale codec cannot decode is decoded
    with replacement, not strictly: the strict decode raised UnicodeDecodeError —
    a ValueError, named by neither `except` arm — which escaped `_HookError`, the
    bus's designed transport-failure channel, and crashed the run instead of
    being classified.

    The exit code is asserted because it pins the sharpest consequence: the hook
    had already run to completion, so a *passing* hook took the run down and its
    verdict was lost with it. U+FFFD is asserted rather than merely "did not
    raise" — under `needs_strict_codec` the codec provably cannot decode the
    byte, so `errors="replace"` is the only thing that could have produced that
    character. Its *count* stays unasserted (that is what varies by codec), and
    the ASCII on both sides pins that only the offending byte was replaced.

    Driven through a real child on purpose: a monkeypatched `subprocess.run`
    never runs the stdlib decode, so such a test passes with the bug restored.

    Ablation: remove `errors="replace"` from `_run_subprocess` and this fails
    with UnicodeDecodeError."""
    # Interpreter is `sys.executable`, never a bare `python`: the tests run under
    # uv, where no `python` need be on PATH. The double quotes are honored by
    # both sh and cmd, so the one string works on either host shell.
    script = tmp_path / "emit383.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'before \\xff after\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )

    rc, out, _err = _run_subprocess(
        f'"{sys.executable}" "{script}"', cwd=str(tmp_path), env={}, timeout=10
    )

    assert rc == 7  # the hook verdict a strict decode used to lose entirely
    assert "�" in out  # the replacement, not a survivor
    assert "before" in out and "after" in out


@pytest.mark.parametrize("fail_closed", [False, True])
def test_interrupted_declarative_hook_is_neither_error_nor_veto(fail_closed):
    """A hook whose tree a hard stop killed (DW-353) journals
    `plugin-hook-interrupted` and re-raises for the engine to stop on — never a
    `plugin-hook-error`, and never a defer veto, even under `fail_closed`.

    Ablation: drop the `except ChildInterrupted` arm and the ChildInterrupted
    still propagates but the `plugin-hook-interrupted` record is missing; catch
    it as `_HookError` instead and the fail_closed row vetoes and does not raise."""

    def interrupted(*_a, **_k):
        raise childrun.ChildInterrupted("hook interrupted by a hard stop request: X")

    journal = _FakeJournal()
    c = ctx()
    bus = HookBus(
        registry_of(declarative("pre_story", blocking=True, fail_closed=fail_closed)),
        journal,
        runner=interrupted,
    )

    with pytest.raises(childrun.ChildInterrupted):
        bus.emit("pre_story", c)

    assert journal.entries == [
        {"kind": "plugin-hook-interrupted", "plugin": "d", "stage": "pre_story"}
    ]
    assert not c.vetoed


def test_real_subprocess_runner_raises_child_interrupted_on_hard_stop(tmp_path):
    """Through the real transport: a pending hard stop surfaces as
    `ChildInterrupted`, not as `_HookError` (which fail_closed would turn into a
    veto)."""
    token = childrun.install_stop_probe(lambda: True)
    try:
        with pytest.raises(childrun.ChildInterrupted):
            _run_subprocess("exit 0", cwd=str(tmp_path), env={}, timeout=10)
    finally:
        childrun.reset_stop_probe(token)


def test_real_subprocess_runner_timeout_is_a_hook_error(tmp_path):
    """The timeout leg keeps its shape through the new runner."""
    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    with pytest.raises(_HookError, match="timed out after 1s"):
        _run_subprocess(f'"{sys.executable}" "{script}"', cwd=str(tmp_path), env={}, timeout=1)


def test_shared_persists_across_stages():
    class P(Plugin):
        def on_pre_dev_phase(self, c):
            c.shared["count"] = c.shared.get("count", 0) + 1

    bus = HookBus(registry_of(py_plugin(P)))
    shared: dict = {}
    for _ in range(3):
        bus.emit("pre_dev_phase", HookContext("pre_dev_phase", shared=shared))
    assert shared == {"count": 3}


# --------------------------------------------------- writer-dispatch callback


def _writer_bus(*loaded: LoadedPlugin, events: list) -> HookBus:
    def runner(cmd, *, cwd, env, timeout):
        events.append(("hook", env["BMAD_LOOP_PLUGIN"]))
        return 0, "", ""

    return HookBus(
        registry_of(*loaded),
        runner=runner,
        on_writer_dispatch=lambda plugin, stage: events.append(("void", plugin, stage)),
    )


def test_writer_dispatch_fires_only_for_bound_active_non_read_only_plugins():
    """The callback names exactly the plugin about to dispatch that is not
    ``read_only``, before its hook runs: a read-only plugin, a plugin not bound
    to the stage and an inactive (untrusted) one dispatch nothing to announce."""
    writer = declarative("pre_story", name="writer")
    reader = LoadedPlugin(
        manifest=manifest("reader", read_only=True, hooks=(HookSpec(stage="pre_story", cmd="X"),))
    )
    unbound = declarative("post_commit", name="unbound")
    inactive = LoadedPlugin(
        manifest=manifest("inactive", hooks=(HookSpec(stage="pre_story", cmd="X"),)),
        trusted=False,
    )
    events: list = []
    _writer_bus(writer, reader, unbound, inactive, events=events).emit("pre_story", ctx())
    assert events == [("void", "writer", "pre_story"), ("hook", "writer"), ("hook", "reader")]


def test_writer_dispatch_fires_once_per_plugin_per_emit():
    """A plugin with both a declarative hook and an ``on_<stage>`` method for the
    stage announces once, and again on the next emit."""
    calls: list = []

    class P(Plugin):
        def on_pre_story(self, c):
            calls.append("py")

    m = manifest("both", hooks=(HookSpec(stage="pre_story", cmd="X"),))
    events: list = []
    bus = _writer_bus(LoadedPlugin(manifest=m, instance=P(m, {})), events=events)
    bus.emit("pre_story", ctx())
    bus.emit("pre_story", ctx())
    assert [e for e in events if e[0] == "void"] == [("void", "both", "pre_story")] * 2
    assert calls == ["py", "py"]


def test_writer_dispatch_covers_python_hooks_and_honours_read_only():
    class P(Plugin):
        def on_pre_story(self, c):
            pass

    events: list = []
    writer = py_plugin(P, "pywriter")
    m = manifest("pyreader", read_only=True)
    reader = LoadedPlugin(manifest=m, instance=P(m, {}))
    _writer_bus(writer, reader, events=events).emit("pre_story", ctx())
    assert events == [("void", "pywriter", "pre_story")]


def test_writer_dispatch_skips_a_bus_disabled_plugin():
    """An instance the bus disabled after it raised dispatches nothing more, so it
    announces nothing more."""

    class Boom(Plugin):
        def on_pre_story(self, c):
            raise RuntimeError("x")

    events: list = []
    bus = _writer_bus(py_plugin(Boom, "boom"), events=events)
    bus.emit("pre_story", ctx())
    bus.emit("pre_story", ctx())
    assert events == [("void", "boom", "pre_story")]


# ====================================================== engine integration


def test_plugin_note_is_journaled_with_plugin_and_stage():
    """`ctx.note()` lands in the journal as `plugin-note`, attributed to the plugin
    that made it and the stage it ran at, in the order the notes were made.
    Ablation: drop the note loop in `_dispatch_python` and this FAILS."""

    class A(Plugin):
        def on_pre_commit(self, c):
            c.note("a.first", "one")
            c.note("a.second")

    class B(Plugin):
        def on_pre_commit(self, c):
            c.note("b.only", "two")

    journal = _FakeJournal()
    c = ctx("pre_commit")
    HookBus(registry_of(py_plugin(A, "a"), py_plugin(B, "b")), journal).emit("pre_commit", c)

    notes = [e for e in journal.entries if e["kind"] == "plugin-note"]
    assert notes == [
        {"kind": "plugin-note", "plugin": "a", "stage": "pre_commit", "code": "a.first",
         "detail": "one"},
        {"kind": "plugin-note", "plugin": "a", "stage": "pre_commit", "code": "a.second",
         "detail": ""},
        {"kind": "plugin-note", "plugin": "b", "stage": "pre_commit", "code": "b.only",
         "detail": "two"},
    ]  # fmt: skip
    assert [n.plugin for n in c.notes] == ["a", "a", "b"]


def test_plugin_note_journaled_when_hook_raises():
    """A note made before the hook raised still reaches the journal, after the
    `plugin-error` record."""

    class Boom(Plugin):
        def on_pre_story(self, c):
            c.note("boom.before", "saw it")
            raise RuntimeError("kaboom")

    journal = _FakeJournal()
    HookBus(registry_of(py_plugin(Boom, "boom")), journal).emit("pre_story", ctx())

    assert journal.kinds() == ["plugin-error", "plugin-note"]
    assert journal.entries[1] == {
        "kind": "plugin-note",
        "plugin": "boom",
        "stage": "pre_story",
        "code": "boom.before",
        "detail": "saw it",
    }


@pytest.mark.parametrize("code", ["", "Tea.x", "-x", ".x", "a b", "a/b", "tea:x", "é"])
def test_plugin_note_rejects_bad_code(code):
    c = ctx()
    with pytest.raises(ValueError, match="note code"):
        c.note(code)
    assert c.notes == ()


def test_plugin_note_detail_truncated():
    from bmad_loop.plugins.context import NOTE_DETAIL_MAX

    journal = _FakeJournal()

    class Long(Plugin):
        def on_pre_story(self, c):
            c.note("long.detail", "x" * (NOTE_DETAIL_MAX + 100))

    HookBus(registry_of(py_plugin(Long)), journal).emit("pre_story", ctx())
    assert NOTE_DETAIL_MAX == 500
    assert journal.entries[0]["detail"] == "x" * 500


# ------------------------------------- declarative unit env + notes (DW-649)

_UNIT_ENV = [
    ("BMAD_LOOP_PROJECT_DIR", {"project_dir": "/p"}, "/p"),
    ("BMAD_LOOP_SPEC_FILE", {"spec_file": "/p/s.md"}, "/p/s.md"),
    ("BMAD_LOOP_TICKET_REF", {"ticket": "view"}, "1.2"),
    ("BMAD_LOOP_INITIATIVE", {"initiative": "init-a"}, "init-a"),
    ("BMAD_LOOP_SWEEP_BUNDLE", {"sweep_bundle": True}, "1"),
    ("BMAD_LOOP_GATE_STARTED_AT", {"gate_started_at": 1764790000.25}, "1764790000.25"),
]
_UNIT_ENV_NAMES = [name for name, _, _ in _UNIT_ENV]


def _ticket_view():
    return TicketView(ref="1.2", id="2", epic_slug="epic-1", epic_id="1")


def _env_of(c: HookContext) -> dict[str, str]:
    seen: list[dict[str, str]] = []

    def runner(cmd, *, cwd, env, timeout):
        seen.append(dict(env))
        return 0, "", ""

    HookBus(registry_of(declarative(c.stage)), runner=runner).emit(c.stage, c)
    return seen[0]


@pytest.mark.parametrize(("name", "kw", "want"), _UNIT_ENV, ids=_UNIT_ENV_NAMES)
def test_declarative_env_carries_each_unit_field_when_set(name, kw, want, monkeypatch):
    """ENV-1: each unit field an in-process hook reads off the context reaches a
    declarative hook as its `BMAD_LOOP_*` name; `ticket` as its `ref`,
    `sweep_bundle` as `1`, `gate_started_at` as `repr(float)`.
    Ablation: drop the field's row from `_hook_env` and its case FAILS (KeyError)."""
    for other in _UNIT_ENV_NAMES:
        monkeypatch.delenv(other, raising=False)
    if kw.get("ticket") == "view":
        kw = {"ticket": _ticket_view()}
    assert _env_of(ctx("pre_commit", **kw))[name] == want


@pytest.mark.parametrize("name", _UNIT_ENV_NAMES)
def test_declarative_env_omits_each_unset_unit_field(name, monkeypatch):
    """ENV-2: on a default context (None / False) the name is absent, never `""`.
    Ablation: write `""` values into the env instead of skipping them and this
    FAILS."""
    monkeypatch.delenv(name, raising=False)
    assert name not in _env_of(ctx("pre_commit"))


@pytest.mark.parametrize("name", [*_UNIT_ENV_NAMES, "BMAD_LOOP_STORY_KEY"])
def test_declarative_env_drops_an_inherited_stale_unit_field(name, monkeypatch):
    """ENV-3: an orchestrator env that exports the name (a run launched from inside
    another session's env) never stands in for an unset field — the hook env
    starts from `os.environ`, so the bus pops it. Covers a pre-existing field too:
    the pop is one rule for every bus-owned key.
    Ablation: remove the `env.pop` in `_hook_env` and every case FAILS."""
    monkeypatch.setenv(name, "/stale")
    assert name not in _env_of(HookContext("pre_commit", run_id="r"))


def _notes_bus(
    output: str,
    *,
    rc: int = 0,
    blocking: bool = False,
    fail_closed: bool = False,
    stderr: str = "",
):
    journal = _FakeJournal()
    bus = HookBus(
        registry_of(declarative("pre_commit", blocking=blocking, fail_closed=fail_closed)),
        journal,
        runner=lambda *a, **k: (rc, output, stderr),
    )
    return bus, journal


def test_declarative_notes_are_journaled_like_ctx_note():
    """NOTE-1: a valid `notes` list on the last stdout line journals one
    `plugin-note` per entry, after the `plugin-hook` row, with exactly the fields
    an in-process `ctx.note()` produces, and lands on `ctx.notes` attributed to the
    plugin. Ablation: drop the `notes` branch in `_apply_stdout` (or the
    `_journal_notes` call in `_dispatch_declarative`) and this FAILS."""
    bus, journal = _notes_bus('log\n{"notes":[{"code":"p.a","detail":"x"},{"code":"p.b"}]}')
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert journal.kinds() == ["plugin-hook", "plugin-note", "plugin-note"]
    assert journal.entries[1:] == [
        {"kind": "plugin-note", "plugin": "d", "stage": "pre_commit", "code": "p.a", "detail": "x"},
        {"kind": "plugin-note", "plugin": "d", "stage": "pre_commit", "code": "p.b", "detail": ""},
    ]  # fmt: skip
    assert [(n.plugin, n.code, n.detail) for n in c.notes] == [("d", "p.a", "x"), ("d", "p.b", "")]


def test_declarative_notes_beside_a_veto_leave_the_veto_unchanged():
    """NOTE-2: notes in the same object as an explicit veto, on a non-zero exit,
    are journaled while the veto resolves exactly as before (the JSON action, no
    extra exit-code defer). Ablation: drop the `notes` branch and the
    `plugin-note` assertion FAILS; let it swallow the veto and the veto
    assertions FAIL."""
    out = '{"notes":[{"code":"p.saw","detail":"y"}],"veto":{"action":"pause","reason":"halt"}}'
    bus, journal = _notes_bus(out, rc=4, blocking=True)
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert [(v.action, v.reason, v.plugin_id) for v in c.vetoes] == [("pause", "halt", "d")]
    assert journal.kinds() == ["plugin-hook", "plugin-note"]
    assert journal.entries[1]["code"] == "p.saw"


@pytest.mark.parametrize(
    ("notes", "errors"),
    [
        ('"oops"', ["notes must be a list, got str"]),
        ("null", ["notes must be a list, got NoneType"]),
        (
            '[{"code":"ok.a"},"s",{"detail":"d"},{"code":"Bad"},{"code":5},{"code":"ok.b"}]',
            [
                "notes[1] must be an object, got str",
                "notes[2] has no code",
                "notes[3]: note code must match",
                "notes[4]: note code must match",
            ],
        ),
    ],
    ids=["not-a-list", "null", "bad-entries"],
)
def test_declarative_malformed_notes_are_journaled_not_fatal(notes, errors):
    """NOTE-3: a non-list `notes` journals one `plugin-note-invalid`; each bad entry
    journals one naming its index and the fault, and the valid siblings still
    land. Never a veto — not even from a blocking `fail_closed` hook — and never
    a raise.
    Ablation: drop the `except ValueError` in `_record_notes` and the bad-entries
    case FAILS with ValueError; drop the `plugin-note-invalid` log and every case
    FAILS."""
    bus, journal = _notes_bus(f'{{"notes":{notes}}}', blocking=True, fail_closed=True)
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    invalid = [e for e in journal.entries if e["kind"] == "plugin-note-invalid"]
    assert [set(e) for e in invalid] == [{"kind", "plugin", "stage", "error"}] * len(errors)
    assert all(e["plugin"] == "d" and e["stage"] == "pre_commit" for e in invalid)
    assert all(e["error"].startswith(want) for e, want in zip(invalid, errors, strict=True))
    valid = [e["code"] for e in journal.entries if e["kind"] == "plugin-note"]
    assert valid == (["ok.a", "ok.b"] if notes.startswith("[") else [])
    assert not c.vetoed


def test_declarative_note_detail_truncated_and_null_is_empty():
    """NOTE-4: a declarative note's detail goes through the same truncation as
    `ctx.note()` (`NOTE_DETAIL_MAX`), and `"detail": null` journals as `""`, not
    `"None"`. Ablation: pass `detail` to `ctx.note` unmapped and the null case
    FAILS (`"None"`)."""
    from bmad_loop.plugins.context import NOTE_DETAIL_MAX

    out = (
        '{"notes":[{"code":"p.long","detail":"' + "x" * 600 + '"},{"code":"p.null","detail":null}]}'
    )
    bus, journal = _notes_bus(out)
    bus.emit("pre_commit", ctx("pre_commit"))

    details = [e["detail"] for e in journal.entries if e["kind"] == "plugin-note"]
    assert details == ["x" * NOTE_DETAIL_MAX, ""]


def test_declarative_stdout_json_survives_a_stderr_warning():
    """ERR-1 (DW-655): a hook that prints its payload on stdout and then a warning
    on stderr still has the payload applied — the note journaled, `shared`
    merged. Ablation: hand `stdout + stderr` to `_apply_stdout` in
    `_run_declarative` (the old combined transport) and the last line is the
    warning, so this FAILS."""
    out = '{"notes":[{"code":"p.a"}],"shared":{"k":1}}\n'
    bus, journal = _notes_bus(out, stderr="warning: x\n")
    c = HookContext("pre_commit", run_id="r", shared={})
    bus.emit("pre_commit", c)

    assert journal.kinds() == ["plugin-hook", "plugin-note"]
    assert journal.entries[1]["code"] == "p.a"
    assert c.shared == {"k": 1}


def test_declarative_malformed_stdout_json_is_journaled_not_fatal():
    """JSON-1 (DW-656): a `{...}` last stdout line that fails to decode (a
    trailing comma) journals exactly one `plugin-hook-json-invalid` naming the
    plugin, stage and decode error; the rest of the payload is ignored (no
    `plugin-note`). Never a veto for rc=0 — not even from a blocking
    `fail_closed` hook — and never a raise.
    Ablation: restore `except json.JSONDecodeError: return None` in `_last_json`
    and the row is missing, so this FAILS; drop the `except` in `_apply_stdout`
    and the emit raises JSONDecodeError."""
    bus, journal = _notes_bus('{"notes":[{"code":"p.a"}],}', blocking=True, fail_closed=True)
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert journal.kinds() == ["plugin-hook-json-invalid", "plugin-hook"]
    invalid = journal.entries[0]
    assert set(invalid) == {"kind", "plugin", "stage", "error"}
    assert invalid["plugin"] == "d" and invalid["stage"] == "pre_commit" and invalid["error"]
    assert not c.vetoed and not c.notes


def test_declarative_oversized_int_stdout_json_is_journaled_not_fatal():
    """A `{...}` last line holding an integer past Python's int-string limit makes
    `json.loads` raise a plain `ValueError`, not `JSONDecodeError`; it is
    journaled as `plugin-hook-json-invalid` like any decode failure and never
    escapes `emit`.
    Ablation: narrow the `except` in `_apply_stdout` back to
    `json.JSONDecodeError` and the emit raises ValueError, so this FAILS."""
    bus, journal = _notes_bus('{"a": ' + "1" * 5000 + "}")
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert journal.kinds() == ["plugin-hook-json-invalid", "plugin-hook"]
    assert journal.entries[0]["error"]
    assert not c.vetoed


def test_declarative_malformed_stdout_json_keeps_the_exit_code_veto():
    """JSON-2: a malformed payload on a blocking hook that exits non-zero is
    journaled, and the ordinary `exited 2` defer veto still applies — the parse
    failure neither vetoes on its own nor suppresses the exit-code veto.
    Ablation: return True from `_apply_stdout`'s decode-error arm and the defer
    veto is suppressed, so this FAILS."""
    bus, journal = _notes_bus('{"veto":{"action":"pause"},}', rc=2, blocking=True)
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert "plugin-hook-json-invalid" in journal.kinds()
    assert [(v.action, "exited 2" in v.reason) for v in c.vetoes] == [("defer", True)]


def test_declarative_plain_text_last_line_is_not_a_json_fault():
    """JSON-3: a last stdout line that is not `{...}`-shaped is advisory text — no
    `plugin-hook-json-invalid` row. Ablation: drop the `{`/`}` shape check in
    `_last_json` (decode every last line) and `done` journals a fault, so this
    FAILS."""
    bus, journal = _notes_bus("done\n")
    c = ctx("pre_commit")
    bus.emit("pre_commit", c)

    assert journal.kinds() == ["plugin-hook"]
    assert not c.vetoed


def test_real_declarative_hook_emits_notes(tmp_path):
    """Through the real `_run_subprocess` transport, a shell hook that prints a
    notes object on its last line journals the note. Ablation: drop the `notes`
    branch in `_apply_stdout` and this FAILS."""
    payload = '{"notes":[{"code":"sh.saw","detail":"via shell"}]}'
    # cmd's `echo` prints the JSON verbatim; POSIX sh uses printf with the
    # payload single-quoted.
    cmd = f"echo {payload}" if sys.platform == "win32" else f"printf '%s\\n' '{payload}'"
    m = manifest("sh", hooks=(HookSpec(stage="pre_commit", cmd=cmd),))
    journal = _FakeJournal()
    HookBus(registry_of(LoadedPlugin(manifest=m)), journal).emit(
        "pre_commit", ctx("pre_commit", repo_root=str(tmp_path))
    )
    assert journal.kinds() == ["plugin-hook", "plugin-note"]
    assert journal.entries[1] == {
        "kind": "plugin-note",
        "plugin": "sh",
        "stage": "pre_commit",
        "code": "sh.saw",
        "detail": "via shell",
    }


def test_real_declarative_hook_notes_survive_a_stderr_line(tmp_path):
    """DW-655 through the real `_run_subprocess` transport: a shell hook prints
    its notes JSON on stdout, then writes a line to stderr, and the note is still
    journaled. Ablation: return `child.stdout + child.stderr` as the stdout
    element of `_run_subprocess` and the last line is `warn`, so this FAILS."""
    payload = '{"notes":[{"code":"sh.saw","detail":"via shell"}]}'
    cmd = (
        f"echo {payload}& echo warn 1>&2"
        if sys.platform == "win32"
        else f"printf '%s\\n' '{payload}'; printf 'warn\\n' >&2"
    )
    m = manifest("sh", hooks=(HookSpec(stage="pre_commit", cmd=cmd),))
    journal = _FakeJournal()
    HookBus(registry_of(LoadedPlugin(manifest=m)), journal).emit(
        "pre_commit", ctx("pre_commit", repo_root=str(tmp_path))
    )
    assert journal.kinds() == ["plugin-hook", "plugin-note"]
    assert journal.entries[1]["code"] == "sh.saw"


class _FakeJournal:
    def __init__(self):
        self.entries: list[dict] = []

    def append(self, kind, **fields):
        self.entries.append({"kind": kind, **fields})

    def kinds(self):
        return [e["kind"] for e in self.entries]


def make_engine(project, script, registry=None, policy=None, **kw):
    run_dir = project.project / ".bmad-loop" / "runs" / "hb-run"
    adapter = MockAdapter(script, usage_per_session=TokenUsage(input_tokens=10, output_tokens=5))
    state = RunState(run_id="hb-run", project=str(project.project), started_at="now")
    engine = Engine(
        paths=project,
        policy=policy or Policy(gates=GatesPolicy(mode="none"), notify=QUIET),
        adapter=adapter,
        run_dir=run_dir,
        journal=Journal(run_dir),
        state=state,
        registry=registry,
        **kw,
    )
    return engine, adapter


def one_story(project, key="1-1-a"):
    write_sprint(project, {"epic-1": "backlog", key: "ready-for-dev"})
    return [dev_effect(project, key), review_effect(project, key, clean=True)]


def test_zero_plugin_run_is_byte_identical(project):
    """No registry passed -> the real registry loads only the data-only `example`
    builtin -> no stage is active -> the journal carries zero plugin entries."""
    engine, _ = make_engine(project, one_story(project))
    summary = engine.run()
    assert summary.done == 1
    # no plugins-active / plugin-veto / plugin-error / plugin-hook entries
    kinds = [e["kind"] for e in engine.journal.entries()]
    assert not any(k.startswith("plugin") for k in kinds)
    assert engine.state.plugin_shared == {}


def test_prompt_mutation_reaches_the_session(project):
    class P(Plugin):
        def on_pre_session(self, c):
            if c.role == "dev":
                c.proposed_prompt = "/custom-dev-prompt"

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "promptmut")))
    engine.run()
    starts = [
        e for e in engine.journal.entries() if e["kind"] == "session-start" and e["role"] == "dev"
    ]
    assert starts and all(e["prompt"] == "/custom-dev-prompt" for e in starts)


def test_commit_message_mutation_reaches_git(project):
    from conftest import git

    class P(Plugin):
        def on_pre_commit(self, c):
            c.proposed_commit_message = f"plugin-authored: {c.story_key}"

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "msgmut")))
    summary = engine.run()
    assert summary.done == 1
    assert git(project.project, "log", "-1", "--format=%s") == "plugin-authored: 1-1-a"


def test_post_dev_verify_reaches_a_real_plugin_through_the_bus(project, monkeypatch):
    """The verifier results and their discriminators survive the REAL dispatch.

    The engine-side tests for this surface swap `engine._bus` for a capture
    double: that proves what the engine BUILDS, but skips everything the bus does
    with it — stage activation, plugin routing, and the read-only view an actual
    `Plugin` subclass receives. This one goes through `HookBus.emit` into a
    registered plugin, so the plumbing itself is covered end to end.

    Ablation: drop `command_results`, `verification_stage` or
    `verification_sequence` from the engine's `post_dev_verify` (or
    `post_review_verify`) emit and the plugin observes that field's default
    (`()` / `None`) instead.
    """
    from bmad_loop import verify

    seen = []

    class P(Plugin):
        def on_post_dev_verify(self, c):
            seen.append((c.verification_stage, c.verification_sequence, c.command_results))

        def on_post_review_verify(self, c):
            seen.append((c.verification_stage, c.verification_sequence, c.command_results))

    result = verify.CommandResult("pytest -q", 0, "tail", "out", "err")
    monkeypatch.setattr(
        verify,
        "run_verify_commands",
        scripted_verify_runner(project.repo_root, lambda: [result]),
    )

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "verifyobs")))
    summary = engine.run()

    assert summary.done == 1
    # the dev pass on `post_dev_verify`, then the review gate's own pass on
    # `post_review_verify` (DW-357), sharing the story's one sequence counter
    assert seen == [("dev", 1, (result,)), ("review", 2, (result,))]
    # and the keys the plugin was handed are the ones its journal records carry,
    # which is the correlation the whole surface exists for.
    for stage, sequence, _ in seen:
        (entry,) = [
            e
            for e in engine.journal.entries()
            if e["kind"] == "verify-command-result"
            and e["verification_stage"] == stage
            and e["verification_sequence"] == sequence
        ]
        assert entry["story_key"] == "1-1-a" and entry["command"] == "pytest -q"


def _resume_committing(project, engine, registry):
    """Resume a run whose task was persisted at COMMITTING (#115 crash state)."""
    state = load_state(engine.run_dir)
    state.clear_pause()
    adapter = MockAdapter([])
    resumed = Engine(
        paths=project,
        policy=engine.policy,
        adapter=adapter,
        run_dir=engine.run_dir,
        journal=Journal(engine.run_dir),
        state=state,
        registry=registry,
    )
    return resumed, adapter


def test_pre_commit_hook_fires_on_commit_resume(project):
    """#115: the commit re-drive skips the pre_commit_gate workflows but must
    still emit the pre_commit hook — the message is regenerated on resume, so
    a plugin's rewrite has to reach the squashed commit.

    Ablation: restore `journal=engine.journal` in `_resume_committing` and the
    clean resume-row assertion fails on inherited log_task/log_pos; the
    persisted-history and active-log premises still pass.
    With the earlier metadata assertion bypassed, each actual resume-commit
    and story-done row also fails the emitted-row metadata assertion (checked
    independently for each kind).
    """

    class P(Plugin):
        def on_pre_commit(self, c):
            c.proposed_commit_message = f"plugin-authored: {c.story_key}"

    reg = registry_of(py_plugin(P, "msgmut"))
    engine, _ = make_engine(project, [], reg)
    committing_crash_state(project, engine)
    log = engine.run_dir / "logs" / "1-1-a-dev-1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"pre-pause session output\n")
    engine.journal.set_active_log("1-1-a-dev-1")
    engine.journal.append("run-start", cycle=1)
    history = engine.journal.entries()
    assert history[-1]["log_task"] == "1-1-a-dev-1"
    assert history[-1]["log_pos"] == log.stat().st_size > 0

    resumed, adapter = _resume_committing(project, engine, reg)
    reopened_history = resumed.journal.entries()
    assert reopened_history[: len(history)] == history
    resumed.journal.append("run-start", cycle=2)
    entries = resumed.journal.entries()
    assert entries[:-1] == reopened_history
    resume_row = entries[-1]
    assert resume_row["kind"] == "run-start" and resume_row["cycle"] == 2
    assert "log_task" not in resume_row and "log_pos" not in resume_row
    summary = resumed.run()

    assert summary.done == 1
    assert adapter.sessions == []
    from conftest import git

    assert git(project.project, "log", "-1", "--format=%s") == "plugin-authored: 1-1-a"
    for kind in ("resume-commit", "story-done"):
        rows = [e for e in resumed.journal.entries() if e["kind"] == kind]
        assert rows
        for row in rows:
            assert "log_task" not in row and "log_pos" not in row


def test_pre_commit_pause_veto_on_commit_resume_escalates(project):
    """A pause veto during the commit re-drive escalates (COMMITTING→ESCALATED
    is the legal move) with the attempt's commits left intact above baseline."""

    class P(Plugin):
        def on_pre_commit(self, c):
            c.veto("pause", "halt")

    reg = registry_of(py_plugin(P, "vpcommit"))
    engine, _ = make_engine(project, [], reg)
    baseline = committing_crash_state(project, engine)

    resumed, _ = _resume_committing(project, engine, reg)
    summary = resumed.run()

    assert summary.paused and summary.escalated == 1
    final = load_state(resumed.run_dir).tasks["1-1-a"]
    assert final.phase == Phase.ESCALATED
    from bmad_loop.verify import rev_parse_head

    assert rev_parse_head(project.project) != baseline  # attempt commits intact


def test_veto_defer_routes_to_defer(project):
    class P(Plugin):
        def on_pre_story(self, c):
            c.veto("defer", "not now")

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "vd")))
    summary = engine.run()
    assert summary.done == 0 and summary.deferred == 1
    kinds = [e["kind"] for e in engine.journal.entries()]
    assert "plugin-veto" in kinds and "story-deferred" in kinds


def test_veto_pause_routes_to_escalation(project):
    class P(Plugin):
        def on_pre_story(self, c):
            c.veto("pause", "halt the line")

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "vp")))
    summary = engine.run()
    assert summary.paused and summary.escalated == 1


@pytest.mark.parametrize(
    ("action", "row", "phase"),
    [("pause", "story-escalated", Phase.ESCALATED), ("defer", "story-deferred", Phase.DEFERRED)],
)
def test_host_loss_in_veto_notify_leaves_the_veto_on_disk(project, monkeypatch, action, row, phase):
    """DW-629. A pre-story `pause` or `defer` veto journals its row, then notifies.
    `_vetoed` saves the terminal phase before the notify, so a host loss inside a
    slow notify command leaves ESCALATED / DEFERRED on disk, not the last save.

    The test snapshots `state.json` inside the notify, because `run()`'s `finally`
    save would otherwise persist the in-memory phase and hide the boundary.

    Ablation, performed: move the arm's `self._save()` back below `gates.notify`
    and the snapshot no longer records the vetoed phase."""
    from bmad_loop import gates

    class HostLoss(BaseException):
        pass

    class P(Plugin):
        def on_pre_story(self, c):
            c.veto(action, "halt the line")

    engine, adapter = make_engine(project, one_story(project), registry_of(py_plugin(P, "vh")))
    state_file = engine.run_dir / "state.json"
    durable: list[bytes] = []

    def host_dies_in_notify(*_args, **_kwargs):
        if not durable and any(e["kind"] == row for e in engine.journal.entries()):
            durable.append(state_file.read_bytes())
            raise HostLoss

    monkeypatch.setattr(gates, "notify", host_dies_in_notify)
    with pytest.raises(HostLoss):
        engine.run()
    state_file.write_bytes(durable[0])

    assert adapter.sessions == []
    assert load_state(engine.run_dir).tasks["1-1-a"].phase == phase


def test_session_veto_retries_then_defers(project):
    # a vetoed dev session synthesizes status="vetoed"; decide_dev retries within
    # budget, then defers — never silently proceeds.
    class P(Plugin):
        def on_pre_dev_session(self, c):
            c.veto("defer", "dev not allowed")

    policy = Policy(
        gates=GatesPolicy(mode="none"),
        notify=QUIET,
        limits=LimitsPolicy(max_dev_attempts=2),
        scm=ScmPolicy(rollback_on_failure=True),  # exercise retry/defer continuation
    )
    # no adapter calls happen (every session is vetoed before launch)
    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "sv")), policy)
    summary = engine.run()
    assert summary.deferred == 1
    vetoes = [e for e in engine.journal.entries() if e["kind"] == "plugin-veto"]
    assert len(vetoes) == 2  # one per dev attempt within budget


def test_plugin_exception_does_not_crash_the_run(project):
    class P(Plugin):
        def on_pre_story(self, c):
            raise RuntimeError("plugin bug")

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "buggy")))
    summary = engine.run()
    assert summary.done == 1  # the story still completed
    assert "plugin-error" in [e["kind"] for e in engine.journal.entries()]


def test_shared_state_persists_into_run_state(project):
    class P(Plugin):
        def on_pre_story(self, c):
            c.shared["seen_story"] = c.story_key

        def on_post_commit(self, c):
            c.shared["committed"] = True

    engine, _ = make_engine(project, one_story(project), registry_of(py_plugin(P, "sh")))
    engine.run()
    assert engine.state.plugin_shared == {"seen_story": "1-1-a", "committed": True}
