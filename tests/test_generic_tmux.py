"""GenericTmuxAdapter tests.

Unit tests need no tmux. The integration tests drive a REAL tmux session but
substitute a tiny shell script for the CLI binary: the script writes
result.json and emits hook-style event files itself (canonical event names,
exactly what each CLI's hook registration produces), exercising spawn / env
propagation / hook-signal waiting / kill end-to-end for any profile.
"""

import copy
import dataclasses
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
import regex
from conftest import REAL_MUX_HANG_CEILING_S, git, json_recursion_payload, real_mux_e2e

from bmad_loop import devcontract, runs
from bmad_loop.adapters import base as adapter_base
from bmad_loop.adapters import env_fault, generic, tmux_base
from bmad_loop.adapters.base import (
    USAGE_LIMIT_BLOCKED,
    USAGE_LIMIT_WAIT,
    ZERO_TOKEN_TIMEOUT_EVIDENCE,
    AdapterTaskDirectoryError,
    SessionHandle,
    SessionResult,
    SessionSpec,
    SpecSnapshot,
)
from bmad_loop.adapters.generic import GenericDevAdapter, GenericTmuxAdapter
from bmad_loop.adapters.multiplexer import MultiplexerError
from bmad_loop.adapters.profile import (
    PARKED_EVENTS,
    PermissionModeSpec,
    get_profile,
    toml_basic_string,
)
from bmad_loop.adapters.tmux_backend import TmuxMultiplexer
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.journal import TASK_CYCLE_ARTIFACTS, Journal
from bmad_loop.model import TokenUsage
from bmad_loop.policy import LimitsPolicy, NotifyPolicy, Policy
from bmad_loop.signals import HookEvent
from bmad_loop.verify import GitTimeoutError

# A bump the filesystem can actually record. NTFS stores ~100ns ticks (FAT, 2s),
# so a 1ns increment rounds away on Windows and the rewritten marker never reads
# as newer than the launch capture — the readback then fails closed and
# `_result_json` returns None. ext4 keeps the nanosecond, which is why a 1ns bump
# only ever reddened the Windows legs. A whole second clears every granularity
# these tests can meet, and matches the bump already used elsewhere in this file.
_MTIME_TICK_NS = 10**9

HAVE_TMUX = sys.platform != "win32" and shutil.which("tmux") is not None

# The read-back decodes artifacts as UTF-8. A spec truncated mid-write (the CLI was
# killed) can end inside a multi-byte sequence; `read_text(encoding="utf-8")` then
# raises UnicodeDecodeError — a ValueError, NOT an OSError.
_BAD_UTF8 = b"\xff\xfe\x00\x01 not utf-8 \x80\x81"

# The line that decides where the fake relay writes its events. Swapped below to
# build the version-skew twin, so the two scripts differ in nothing else.
_EVENTS_LINE = 'ed="$BMAD_LOOP_EVENTS_DIR"'
_LEGACY_EVENTS_LINE = 'ed="$BMAD_LOOP_RUN_DIR/events"'

FAKE_CLI = """#!/bin/bash
# fake CLI: last positional arg is the prompt; env comes from tmux -e. A trailing
# `--session-id <id>` (the claude profile's session_id_flag, DW-505) is the
# caller-chosen session id: honor it as real claude does, else "fake-1".
sid="fake-1"
if [ "$#" -ge 2 ] && [ "${@: -2:1}" = "--session-id" ]; then
    sid="${@: -1}"
    set -- "${@:1:$(( $# - 2 ))}"
fi
prompt="${@: -1}"
ts=$(date +%s%N)
ed="$BMAD_LOOP_EVENTS_DIR"
mkdir -p "$ed" "$BMAD_LOOP_RUN_DIR/tasks/$BMAD_LOOP_TASK_ID"
printf '{"ts": %s, "event": "SessionStart", "task_id": "%s", "session_id": "%s"}' \\
    "$ts" "$BMAD_LOOP_TASK_ID" "$sid" > "$ed/$ts-$BMAD_LOOP_TASK_ID-SessionStart.json"
echo "{\\"workflow\\": \\"auto-dev\\", \\"prompt\\": \\"$prompt\\", \\"fake_sid\\": \\"$sid\\"}" \\
    > "$BMAD_LOOP_RUN_DIR/tasks/$BMAD_LOOP_TASK_ID/result.json"
ts2=$(( ts + 1 ))
printf '{"ts": %s, "event": "Stop", "task_id": "%s", "session_id": "%s"}' \\
    "$ts2" "$BMAD_LOOP_TASK_ID" "$sid" > "$ed/$ts2-$BMAD_LOOP_TASK_ID-Stop.json"
sleep 60  # stay alive like an idle interactive session
"""

# What a relay installed before #494 knows: only the in-tree location. Pairing it
# with a current orchestrator is the version-skew case the dual poll covers, and
# it is the ordinary state of any project whose `.bmad-loop/bmad_loop_hook.py`
# copy predates the move.
LEGACY_EVENTS_FAKE_CLI = FAKE_CLI.replace(_EVENTS_LINE, _LEGACY_EVENTS_LINE)


def make_adapter(
    tmp_path, profile_name="claude", binary=None, extra_args=None, mux=None, **policy_kw
) -> GenericTmuxAdapter:
    # session_name derives from run_dir.name, and the live tests all share one
    # tmux server — a fixed "run" name races one test's kill-session teardown
    # against another's new-window under pytest-xdist. Production run dirs are
    # unique run ids, so unique-per-adapter matches reality.
    run_dir = tmp_path / f"run-{uuid.uuid4().hex[:8]}"
    policy = Policy(limits=LimitsPolicy(**policy_kw) if policy_kw else LimitsPolicy())
    profile = get_profile(profile_name)
    return GenericTmuxAdapter(
        run_dir=run_dir,
        policy=policy,
        profile=profile,
        binary=binary,
        extra_args=extra_args,
        mux=mux,
        # As `runsetup.make_adapters` does: the primary channel is out of the
        # project tree (#494), keyed by run. Under `tmp_path` rather than the real
        # state root only because these are unit tests; what matters is that it is
        # NOT `run_dir / "events"`, so every test here drives the production shape
        # (out-of-tree primary, in-tree legacy still under poll).
        events_dir=tmp_path / "state" / run_dir.name / "events",
    )


def test_ensure_session_tags_project(tmp_path, monkeypatch, force_tmux_backend):
    """A freshly created agent session is stamped with its project so a cleanup
    in another project never prunes this run. The set-option now flows through
    the tmux backend, so patch its subprocess seam. ``force_tmux_backend`` pins
    tmux against any installed win32-matching external backend (a no-op on a
    stock POSIX box) — the adapter's default ``mux`` is ``get_multiplexer()``."""
    from bmad_loop import runs

    project = tmp_path
    run_dir = project / ".bmad-loop" / "runs" / "RID"  # parents[2] == project
    adapter = GenericTmuxAdapter(
        run_dir=run_dir, policy=Policy(limits=LimitsPolicy()), profile=get_profile("claude")
    )

    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        rc = 1 if argv[2] == "has-session" else 0  # session missing -> create it
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake_run)
    adapter._ensure_session()

    assert [c for c in calls if c[2] == "set-option"] == [
        [
            "tmux",
            "-u",
            "set-option",
            "-t",
            adapter.session_name,
            runs.PROJECT_OPTION,
            runs.project_tag(project),
        ]
    ]


class _SharedRegistryMux:
    """A shared (honoured, #729) registry already holding `name`, tagged `tag`."""

    def __init__(self, name, tag):
        self._name, self._tag = name, tag
        self.created: list[str] = []
        self.killed: list[str] = []

    def has_registry_namespace(self):
        return True

    def registry_root(self):
        return "/shared-registry"

    def session_name_key(self, name):
        return name

    def has_session(self, name):
        return name == self._name

    def list_sessions_reporting(self, *, on_fault=None):
        return [self._name]

    def session_options(self, _option):
        return {self._name: self._tag} if self._tag else {}

    def new_session(self, name, *_args):
        self.created.append(name)

    def kill_session(self, name):
        self.killed.append(name)


@pytest.mark.parametrize("tag", ["0123456789abcdef", ""], ids=["foreign", "untagged"])
def test_ensure_session_refuses_to_adopt_another_projects_session(tmp_path, tag):
    """In a registry shared with another project, an existing same-named
    session may be that project's: adopting it would open this run's windows
    inside it, under its tag. The launch fails with a clear error instead.

    Ablate the gate in `_ensure_session` and it returns as if the session were
    this run's own."""
    run_dir = tmp_path / ".bmad-loop" / "runs" / "RID"  # parents[2] == project
    mux = _SharedRegistryMux("bmad-loop-RID", tag)
    adapter = GenericTmuxAdapter(
        run_dir=run_dir,
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        mux=mux,
    )

    with pytest.raises(MultiplexerError, match="refusing to launch into the existing session"):
        adapter._ensure_session()
    assert mux.created == []
    assert mux.killed == []  # a session it FOUND is never torn down


class _TagFailingMux:
    """No session exists yet; minting one works, tagging it raises. Records the
    session lifecycle so a teardown is observable, and models the backend kill
    as what it is by contract: best-effort, so it can fail silently (`stuck`),
    raise (`kill_fault`), or leave a registry that cannot be read back
    (`list_fault`)."""

    def __init__(self, *, kill_fault=None, stuck=False, list_fault=None):
        self.sessions: list[str] = []
        self.created: list[str] = []
        self.killed: list[str] = []
        self.tag_fault = MultiplexerError("set-option failed: transient")
        self._kill_fault = kill_fault
        self._stuck = stuck
        self._list_fault = list_fault

    def has_session(self, name):
        return name in self.sessions

    def session_name_key(self, name):
        return name

    def new_session(self, name, *_args):
        self.created.append(name)
        self.sessions.append(name)

    def set_session_option(self, name, option, value):
        raise self.tag_fault

    def kill_session(self, name):
        self.killed.append(name)
        if self._kill_fault is not None:
            raise self._kill_fault
        if not self._stuck:
            self.sessions.remove(name)

    def list_sessions_reporting(self, *, on_fault=None):
        if self._list_fault is not None:
            assert on_fault is not None
            on_fault(self._list_fault)
            return []
        return list(self.sessions)


def _tag_failing_adapter(tmp_path, mux):
    return GenericTmuxAdapter(
        run_dir=tmp_path / ".bmad-loop" / "runs" / "RID",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        mux=mux,
    )


def test_ensure_session_tears_down_a_session_it_could_not_tag(tmp_path):
    """Left standing, an untagged session blocks its run id for good in a shared
    registry (#729): the ownership gate reads it as foreign and the kill and
    cleanup paths refuse it. The session this call just minted is torn down by
    that exact name, confirmed gone, and the ORIGINAL error propagates.

    Ablate the teardown and `mux.killed` is empty."""
    mux = _TagFailingMux()
    adapter = _tag_failing_adapter(tmp_path, mux)

    with pytest.raises(MultiplexerError) as caught:
        adapter._ensure_session()

    assert caught.value is mux.tag_fault
    assert mux.created == mux.killed == ["bmad-loop-RID"]
    assert mux.sessions == []


@pytest.mark.parametrize(
    ("teardown", "said"),
    [
        ("raises", "could not be confirmed gone (kill-session failed: gone wrong)"),
        ("silent", "is still there after tearing it down"),
        ("unlistable", "could not be confirmed gone (list-sessions failed: rc 1)"),
    ],
)
def test_ensure_session_says_so_when_the_teardown_did_not_land(tmp_path, teardown, said):
    """The backend kill is best-effort and silent by contract, so a teardown is
    read back, not assumed: a kill that raised, one that silently left the
    session, and a registry that cannot be listed each raise one error naming
    the tag fault and the leftover, chained from the tag fault.

    Ablate the read-back (trust the kill) and the `silent` and `unlistable` rows
    re-raise the bare tag fault instead."""
    kill_fault = MultiplexerError("kill-session failed: gone wrong")
    mux = _TagFailingMux(
        kill_fault=kill_fault if teardown == "raises" else None,
        stuck=teardown == "silent",
        list_fault="list-sessions failed: rc 1" if teardown == "unlistable" else None,
    )
    adapter = _tag_failing_adapter(tmp_path, mux)

    with pytest.raises(MultiplexerError) as caught:
        adapter._ensure_session()

    assert caught.value is not mux.tag_fault
    assert caught.value.__cause__ is mux.tag_fault
    assert said in str(caught.value)
    assert "transient" in str(caught.value) and "remove it by hand" in str(caught.value)


def test_ensure_session_reports_a_silent_teardown_failure_on_the_real_backend(
    tmp_path, monkeypatch, force_tmux_backend
):
    """The bundled backend, not a double: `set-option` fails, `kill-session` fails
    silently (the seam's `check=False`), and the listing still names the session.
    The operator is told it is still there.

    Ablate the read-back and the bare tag fault surfaces instead."""
    project = tmp_path
    run_dir = project / ".bmad-loop" / "runs" / "RID"
    adapter = GenericTmuxAdapter(
        run_dir=run_dir, policy=Policy(limits=LimitsPolicy()), profile=get_profile("claude")
    )
    name = adapter.session_name
    monkeypatch.setattr(tmux_base.shutil, "which", lambda _b: "/usr/bin/tmux")

    def fake_run(argv, **kwargs):
        verb = argv[2]
        if verb == "has-session":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        if verb in ("set-option", "kill-session"):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="server busy")
        if verb == "list-sessions":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{name}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake_run)

    with pytest.raises(MultiplexerError, match="is still there after tearing it down") as caught:
        adapter._ensure_session()
    assert isinstance(caught.value.__cause__, MultiplexerError)


def test_ensure_session_reuses_its_own_session_in_a_shared_registry(tmp_path):
    """The other half: this run's own tagged session (a resume) is reused."""
    run_dir = tmp_path / ".bmad-loop" / "runs" / "RID"
    mux = _SharedRegistryMux("bmad-loop-RID", runs.project_tag(tmp_path))
    adapter = GenericTmuxAdapter(
        run_dir=run_dir,
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        mux=mux,
    )

    adapter._ensure_session()
    assert mux.created == []
    assert mux.killed == []  # a session it FOUND is never torn down


def make_spec(tmp_path, task_id="1-1-a-dev-1", timeout_s=30.0, model="sonnet") -> SessionSpec:
    return SessionSpec(
        task_id=task_id,
        role="dev",
        prompt="/bmad-dev-auto 1-1-a",
        cwd=tmp_path,
        env={"BMAD_LOOP_MODE": "1", "BMAD_LOOP_TASK_ID": task_id},
        model=model,
        timeout_s=timeout_s,
    )


def test_build_command_claude(tmp_path):
    adapter = make_adapter(tmp_path)
    cmd = adapter.build_command(make_spec(tmp_path))
    assert cmd.startswith("claude '/bmad-dev-auto 1-1-a' --permission-mode bypassPermissions")
    assert cmd.endswith("--model sonnet")


def test_build_command_codex_renders_skill_mention(tmp_path):
    adapter = make_adapter(tmp_path, profile_name="codex")
    cmd = adapter.build_command(make_spec(tmp_path))
    binary = shutil.which("codex") or "codex"
    assert cmd.startswith(
        f"{binary} --no-daemon 'Use the $bmad-dev-auto skill now, and use subagents as needed: 1-1-a'"
    )
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd
    assert cmd.endswith("--model sonnet")


def test_build_command_codex_passes_no_daemon_before_the_prompt(tmp_path):
    """#901: `--no-daemon` keeps tools and hooks in the window's env, and it is a
    top-level Codex flag, so it sits right after the binary."""
    adapter = make_adapter(tmp_path, profile_name="codex")
    argv = adapter.interactive_argv(make_spec(tmp_path))
    assert argv[1] == "--no-daemon"
    assert argv[2].startswith("Use the $bmad-dev-auto skill now")


def test_codex_extra_args_keep_no_daemon(tmp_path):
    """A user `extra_args` replaces the profile's bypass_args, never its
    launch_args, so `--no-daemon` survives it."""
    adapter = make_adapter(tmp_path, profile_name="codex", extra_args=("--custom-flag",))
    argv = adapter.interactive_argv(make_spec(tmp_path))
    assert argv[1] == "--no-daemon"
    assert "--custom-flag" in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv


def test_interactive_argv_renders_the_specs_skill_dir(tmp_path):
    """The engine's located skill folder (`SessionSpec.skill_dir`) reaches the
    copilot prompt's `{skill_dir}`; without one the prompt keeps the relative
    `.agents/skills/<skill>` spelling. Ablation: drop `skill_dir=spec.skill_dir`
    at the generic `render_prompt` call and the first assertion FAILS."""
    adapter = make_adapter(tmp_path, profile_name="copilot")
    folder = str(tmp_path / "home" / ".agents" / "skills" / "bmad-dev-auto")
    located = dataclasses.replace(make_spec(tmp_path), skill_dir=folder)
    assert adapter.interactive_argv(located)[2].startswith(f"LOAD the FULL {folder}/SKILL.md,")
    plain = adapter.interactive_argv(make_spec(tmp_path))
    assert plain[2].startswith("LOAD the FULL .agents/skills/bmad-dev-auto/SKILL.md,")


def test_build_command_gemini_uses_interactive_flag(tmp_path):
    adapter = make_adapter(tmp_path, profile_name="gemini")
    cmd = adapter.build_command(make_spec(tmp_path))
    assert cmd.startswith("gemini -i '/bmad-dev-auto 1-1-a' --approval-mode=yolo")
    assert cmd.endswith("--model sonnet")


@pytest.mark.parametrize("profile_name", ["claude", "codex", "gemini"])
def test_effort_never_reaches_the_generic_argv_or_env(tmp_path, profile_name):
    """#643: the tmux generic family has no channel for a reasoning-effort value,
    so `SessionSpec.effort` is ignored — argv and env are byte-identical to an
    effort-less spec's (and `config_digest` therefore stays untouched). The
    carrier is the opencode-http adapter; validate warns about this family."""
    adapter = make_adapter(tmp_path, profile_name=profile_name)
    plain = make_spec(tmp_path)
    with_effort = dataclasses.replace(plain, effort="max")
    assert with_effort.effort == "max"  # the field landed (kept LAST on SessionSpec)
    assert adapter.interactive_argv(with_effort) == adapter.interactive_argv(plain)
    assert adapter.interactive_env(with_effort) == adapter.interactive_env(plain)
    assert "max" not in adapter.build_command(with_effort)


def test_extra_args_replace_profile_bypass(tmp_path):
    adapter = make_adapter(tmp_path, extra_args=("--custom-flag",))
    cmd = adapter.build_command(make_spec(tmp_path))
    assert "--custom-flag" in cmd
    assert "bypassPermissions" not in cmd


def test_a_sandboxed_profile_launches_its_mode_args_in_the_bypass_slot(tmp_path):
    """#727: `adapter.permission_mode` is resolved INTO the profile
    (`for_permission_mode` swaps `bypass_args` for the mode's args), so the
    generic argv carries those args exactly where bypass_args sat, after the
    prompt, and `build_command` quotes a JSON token as the one shell word it is."""
    settings = '{"sandbox": {"enabled": true}}'
    base = dataclasses.replace(
        get_profile("claude"),
        permission_modes={"sandboxed": PermissionModeSpec(args=("--mode-flag", settings))},
    )
    adapter = make_adapter(tmp_path)
    adapter.profile = base.for_permission_mode("sandboxed", platform="linux")
    argv = adapter.interactive_argv(make_spec(tmp_path))
    prompt_at = next(i for i, a in enumerate(argv) if a.startswith("/bmad-dev-auto"))
    assert argv[prompt_at + 1 : prompt_at + 3] == ["--mode-flag", settings]
    assert "bypassPermissions" not in argv
    cmd = adapter.build_command(make_spec(tmp_path))
    assert shlex.quote(settings) in cmd
    assert shlex.split(cmd)[prompt_at + 2] == settings


def _grant_adapter(tmp_path, profile_name="codex", mode="sandboxed", extra_args=None):
    adapter = make_adapter(tmp_path, profile_name=profile_name, extra_args=extra_args)
    adapter.profile = get_profile(profile_name).for_permission_mode(mode, platform="linux")
    return adapter


def _linked_worktree(project) -> Path:
    wt = project.project.parent / "wt"
    git(project.project, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    (wt / "nested").mkdir()  # a nested project's sessions run below the worktree root
    return wt


def test_sandboxed_codex_in_a_linked_worktree_is_granted_its_gitdir_and_common_dir(
    tmp_path, project
):
    """DW-599: Codex's sandbox keeps a linked worktree's gitdir and the shared
    common dir read-only, so the sandboxed launch appends the mode's
    `linked_worktree_args` with both exact paths, after the mode args (its later
    `default_permissions` must win) and before the model flag.

    ABLATION: return () from `_linked_worktree_grant` and this reddens."""
    wt = _linked_worktree(project)
    adapter = _grant_adapter(tmp_path)
    mode_args = list(adapter.profile.bypass_args)
    gitdir = toml_basic_string(str((project.project / ".git" / "worktrees" / "wt").resolve()))
    common = toml_basic_string(str((project.project / ".git").resolve()))
    grant = [
        "-c",
        'permissions.bmad_loop_worktree.extends="bmad_loop"',
        "-c",
        f'permissions.bmad_loop_worktree.filesystem={{{gitdir}="write",{common}="write"}}',
        "-c",
        'default_permissions="bmad_loop_worktree"',
    ]
    for cwd in (wt, wt / "nested"):
        argv = adapter.interactive_argv(dataclasses.replace(make_spec(tmp_path), cwd=cwd))
        start = argv.index(mode_args[0])
        assert argv[start:] == [*mode_args, *grant, "--model", "sonnet"]


def test_no_linked_worktree_grant_in_a_main_checkout(tmp_path, project):
    adapter = _grant_adapter(tmp_path)
    argv = adapter.interactive_argv(dataclasses.replace(make_spec(tmp_path), cwd=project.project))
    assert argv[-4:-2] == ["--ask-for-approval", "never"]  # the mode args end the slot
    assert not any("bmad_loop_worktree" in a for a in argv)


@pytest.mark.parametrize(
    ("profile_name", "mode", "extra_args"),
    [
        ("codex", "bypass", None),
        ("claude", "sandboxed", None),  # a sandbox that needs no grant declares none
        ("codex", "sandboxed", ("--custom",)),  # extra_args replaces the mode args, grant too
    ],
    ids=["bypass", "non-codex", "extra-args"],
)
def test_no_linked_worktree_grant_without_a_declaring_mode(
    tmp_path, project, monkeypatch, profile_name, mode, extra_args
):
    """No grant, and git is not even asked: a broken git must not fail a launch
    that owes no grant."""
    wt = _linked_worktree(project)

    def no_git(*_a, **_k):
        raise AssertionError("git asked for a launch that owes no grant")

    monkeypatch.setattr(generic, "git_bytes", no_git)
    adapter = _grant_adapter(tmp_path, profile_name, mode, extra_args)
    argv = adapter.interactive_argv(dataclasses.replace(make_spec(tmp_path), cwd=wt))
    assert not any("bmad_loop_worktree" in a for a in argv)


def test_a_linked_worktree_grant_fault_refuses_the_launch(tmp_path, monkeypatch):
    """A git fault while resolving the paths raises rather than launching a
    session that could not commit. Covers a cwd git disowns (rc != 0) and a git
    that raises (timeout / spawn failure).

    ABLATION: return None from `_linked_worktree_git_dirs` on a fault and both
    cases launch."""
    adapter = _grant_adapter(tmp_path)
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    spec = dataclasses.replace(make_spec(tmp_path), cwd=plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(generic.LinkedWorktreeGrantError, match="could not read the git dirs"):
        adapter.build_command(spec)

    def hung(*_a, **_k):
        raise GitTimeoutError("git timed out")

    monkeypatch.setattr(generic, "git_bytes", hung)
    with pytest.raises(generic.LinkedWorktreeGrantError, match="git timed out"):
        adapter.interactive_argv(spec)


def test_read_result_variants(tmp_path):
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    assert adapter._read_result("t1") is None  # missing
    (task_dir / "result.json").write_text("{broken")
    assert adapter._read_result("t1") is None  # malformed
    (task_dir / "result.json").write_text('["not a dict"]')
    assert adapter._read_result("t1") is None  # wrong shape
    (task_dir / "result.json").write_bytes(_BAD_UTF8)
    assert adapter._read_result("t1") is None  # invalid UTF-8
    (task_dir / "result.json").write_text('{"clean": true}')
    assert adapter._read_result("t1") == {"clean": True}  # valid rewrite


def test_read_result_degrades_a_plain_decoder_value_error(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    marker = '{"value":"decoder-value-error"}'
    (task_dir / "result.json").write_text(marker)
    real_loads = json.loads

    def loads_with_value_error(data, *args, **kwargs):
        if data == marker:
            raise ValueError("synthetic decoder value error")
        return real_loads(data, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(generic.json, "loads", loads_with_value_error)
        assert adapter._read_result("t1") is None

    valid_unicode = {"escalations": [{"severity": "PREFERENCE", "detail": "café 🚀"}]}
    (task_dir / "result.json").write_text(
        json.dumps(valid_unicode, ensure_ascii=False), encoding="utf-8"
    )
    assert adapter._read_result("t1") == valid_unicode


def test_read_result_degrades_a_decoder_recursion_error(tmp_path):
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    nested = '{"value":' + json_recursion_payload() + "}"
    with pytest.raises(RecursionError):
        json.loads(nested)

    (task_dir / "result.json").write_text(nested)

    assert adapter._read_result("t1") is None


def _refuse_result_metadata(monkeypatch, path):
    """Refuse `stat()` on ``path`` and pin `Path.is_file` False for it — 3.14's
    answer to that refusal — so a reader that went back to `is_file()` would see
    "absent" on every runtime, not only on 3.14."""
    real_stat, real_is_file = Path.stat, Path.is_file

    def refused_stat(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError(13, "task directory is not searchable", str(candidate))
        return real_stat(candidate, *args, **kwargs)

    def swallowed_is_file(candidate, *args, **kwargs):
        return False if candidate == path else real_is_file(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", refused_stat)
    monkeypatch.setattr(Path, "is_file", swallowed_is_file)


def test_read_result_degrades_an_unreadable_existence_probe(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    _refuse_result_metadata(monkeypatch, adapter._result_path("t1"))

    assert adapter._read_result("t1") is None


def test_load_result_document_raises_a_refused_probe_instead_of_reporting_absence(
    tmp_path, monkeypatch
):
    """`None` is absence alone (#752): the sweep diagnostic reports it as `missing`,
    so a metadata refusal must raise and read as `unreadable` on every runtime.

    Ablation: restore `if not path.is_file(): return None` and this fails."""
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    assert generic.load_result_document(adapter.tasks_dir, "t1") is None  # absent
    (task_dir / "result.json").mkdir()
    assert generic.load_result_document(adapter.tasks_dir, "t1") is None  # not a regular file
    (task_dir / "result.json").rmdir()
    (tmp_path / "plain").write_text("x")
    assert generic.load_result_document(tmp_path / "plain", "t1") is None  # non-dir component

    (task_dir / "result.json").write_text('{"clean": true}')
    _refuse_result_metadata(monkeypatch, adapter._result_path("t1"))
    with pytest.raises(PermissionError):
        generic.load_result_document(adapter.tasks_dir, "t1")


def test_read_result_rejects_data_that_plugin_deepcopy_cannot_handle(tmp_path):
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    depth = sys.getrecursionlimit() // 2
    nested = '{"value":' + ("[" * depth) + "0" + ("]" * depth) + "}"
    parsed = json.loads(nested)
    with pytest.raises(RecursionError):
        copy.deepcopy(parsed)
    (task_dir / "result.json").write_text(nested)

    assert adapter._read_result("t1") is None


def test_read_result_rejects_lone_surrogates_and_recovers_after_rewrite(tmp_path):
    adapter = make_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    escaped_surrogate = '{"escalations":[{"severity":"CRITICAL","detail":"\\ud800"}]}'
    parsed = json.loads(escaped_surrogate)
    with pytest.raises(UnicodeEncodeError):
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    (task_dir / "result.json").write_text(escaped_surrogate)

    assert adapter._read_result("t1") is None

    (task_dir / "result.json").write_text('{"clean": true}')
    assert adapter._read_result("t1") == {"clean": True}


def test_await_result_grace_expires_fast(tmp_path):
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t1").mkdir(parents=True)
    start = time.monotonic()
    assert adapter._await_result("t1", grace_s=0.2) is None
    assert time.monotonic() - start < 5


# ------------------------------------------- verified kill escalation (#157)
#
# GenericAdapter.kill was a single best-effort kill_window with no verification
# the window died. These pin the new bounded escalation: verify within
# teardown_grace_s, then force-kill the pane pids and re-kill — degrading
# cleanly for a backend that doesn't offer window_pane_pids (herdr returns the
# seam default []).


class _TeardownMux:
    """Only the ops kill() drives — kill_window, list_window_ids (teardown
    verification), window_pane_pids — with scriptable survival: the window stays alive until
    ``survives_kills`` kill_window calls have landed."""

    def __init__(self, survives_kills=0, pids=()):
        self.survives_kills = survives_kills
        self.pids = list(pids)
        self.kill_windows = 0
        self.liveness_probes = 0
        self.pane_pid_reads = 0

    def kill_window(self, target):
        self.kill_windows += 1

    def list_window_ids(self, session):
        self.liveness_probes += 1
        return ["@w1"] if self.kill_windows <= self.survives_kills else []

    def window_pane_pids(self, target):
        self.pane_pid_reads += 1
        return list(self.pids)


class _RecordingHost:
    """A tiny process-tree model for the reap path. ``alive`` is the set of live
    pids; ``descendants_map`` gives each pid's transitive children (the pre-kill
    harvest reads it); ``ignore_terminate`` pids survive SIGTERM so a force_kill is
    required (the terminate-precedes-force-kill case); ``no_identity`` pids report
    identity ``None`` (the unconfirmable case). terminate/force_kill record the call
    and — unless ignored — drop the pid from ``alive``, so the reap's poll converges."""

    def __init__(
        self, alive=(), descendants_map=None, ignore_terminate=(), no_identity=(), reused=()
    ):
        self.alive = set(alive)
        self.descendants_map = dict(descendants_map or {})
        self.ignore_terminate = set(ignore_terminate)
        self.no_identity = set(no_identity)
        # pids recycled to a different process since harvest: still alive, but the
        # recorded identity no longer matches — alive_and_ours must read them not-ours.
        self.reused = set(reused)
        self.force_killed: list[int] = []
        self.terminated: list[int] = []

    def descendants(self, pid):
        # The real seam stamps identity during enumeration; the fake mirrors that,
        # still emitting None for no_identity pids so the adapter's unconfirmable
        # guard stays exercised (the contract allows None where no stamp exists).
        return {child: self.identity(child) for child in self.descendants_map.get(pid, ())}

    def identity(self, pid):
        return None if pid in self.no_identity else float(pid)

    def is_alive(self, pid):
        # Bare existence — a recycled pid still reads alive here (that's the point:
        # the reap must not treat this as licence to signal an unconfirmable pid).
        return pid in self.alive

    def alive_and_ours(self, pid, identity):
        if pid in self.reused or pid not in self.alive:
            return False  # recycled pid or gone → not ours
        return identity is None or identity == self.identity(pid)  # None → bare-liveness degrade

    def terminate(self, pid):
        self.terminated.append(pid)
        if pid not in self.ignore_terminate:
            self.alive.discard(pid)

    def force_kill(self, pid):
        self.force_killed.append(pid)
        self.alive.discard(pid)


def _kill_handle() -> SessionHandle:
    return SessionHandle(task_id="3-1-dev-1", native_id="@w1")


class _RetainedDeadPaneMux:
    """A window a user's `remain-on-exit on` keeps listed after its CLI exited."""

    def list_window_ids(self, session):
        return ["@w1"]

    def window_alive(self, session, window_id):
        return False


def test_window_alive_asks_the_mux_not_window_membership(tmp_path):
    """#950: membership in list_window_ids cannot see a dead pane the
    multiplexer retains, so the probe must route through `mux.window_alive` or
    the session stalls instead of crashing."""
    adapter = make_adapter(tmp_path, mux=_RetainedDeadPaneMux())
    assert adapter._window_alive(_kill_handle()) is False


def test_kill_rekills_a_listed_window_whose_pane_is_dead(tmp_path, monkeypatch):
    """Under `remain-on-exit on` the pane reads dead while the window stays
    listed, so teardown verifies by membership: a kill that missed the window
    is re-killed rather than read as done. Ablation: verify with window_alive
    and kill_window runs once."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)

    class _Mux(_TeardownMux):
        def window_alive(self, session, window_id):
            return False

    mux = _Mux(survives_kills=1)
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert mux.kill_windows == 2


def _lifecycle_lines(adapter, task_id="3-1-dev-1"):
    path = adapter.tasks_dir / task_id / "session-lifecycle.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_kill_returns_on_first_dead_probe_without_escalating(tmp_path, monkeypatch):
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    mux = _TeardownMux(survives_kills=0)
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert mux.kill_windows == 1
    assert mux.liveness_probes == 1
    # #183: the clean end now reads the pane pids exactly ONCE (the pre-harvest
    # snapshot), yet — no straggler and the window dead on probe 1 — it still
    # performs no window re-kill and no escalation, leaving no breadcrumb.
    assert mux.pane_pid_reads == 1
    assert _lifecycle_lines(adapter) == []


def test_kill_reaps_clean_end_straggler(tmp_path, monkeypatch):
    """Clean end (window dead on probe 1) with a detached straggler harvested
    pre-kill: it is terminated, then force-killed (it ignored SIGTERM), all within
    the grace. terminate must precede force_kill so a mid-write process can flush."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    # pane root 100 dies with the window; the setsid child 200 (a harvested child of
    # 100, its own session at runtime) survives the pane-pgid kill and must be reaped.
    host = _RecordingHost(alive={200}, descendants_map={100: [200]}, ignore_terminate={200})
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=0, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert mux.pane_pid_reads == 1  # harvested once, pre-kill
    assert mux.kill_windows == 1  # window died on the first strike — no re-kill
    assert host.terminated == [200]
    assert host.force_killed == [200]  # ignored SIGTERM → force-killed within grace
    events = _lifecycle_lines(adapter)
    assert [e["event"] for e in events] == ["straggler-reap", "kill-outcome"]
    assert events[0]["pids"] == [200]
    assert events[1]["forced"] == [200]
    assert events[1]["unreaped"] == []  # reaped clean (distinct key from the wedged `alive`)


def test_kill_clean_end_no_stragglers_leaves_no_breadcrumb(tmp_path, monkeypatch):
    """Clean end, harvested tree already dead: the pane pids are read once and the
    window killed once, but the reap finds nothing — no terminate, no force_kill, no
    breadcrumb (the #157 clean path, now with a one-time pre-harvest read)."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    host = _RecordingHost(alive=set(), descendants_map={100: [200]})
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=0, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert mux.pane_pid_reads == 1
    assert mux.kill_windows == 1
    assert host.terminated == []
    assert host.force_killed == []
    assert _lifecycle_lines(adapter) == []


def test_kill_never_signals_identity_none_straggler(tmp_path, monkeypatch):
    """A harvested straggler whose identity could not be read (None) is
    unconfirmable — a possible pid reuse — so it is never signalled AT ALL: no
    terminate, no force-kill, and no poll burning the grace deadline (even a
    SIGTERM to a recycled pid kills an innocent process). It rides out the grace
    untouched, recorded honestly as unreaped; with nothing actually signalled
    there is no straggler-reap breadcrumb, only the kill-outcome."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    host = _RecordingHost(
        alive={200}, descendants_map={100: [200]}, ignore_terminate={200}, no_identity={200}
    )
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=0, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.terminated == []  # identity None → never signalled (possible reuse)
    assert host.force_killed == []
    events = _lifecycle_lines(adapter)
    assert [e["event"] for e in events] == ["kill-outcome"]
    assert events[0]["forced"] == []
    assert events[0]["unreaped"] == [200]  # unconfirmable → left alive, recorded honestly


def test_kill_reap_skips_reused_harvested_pid(tmp_path, monkeypatch):
    """A harvested pid recycled to an unrelated process since the pre-kill snapshot
    reads not-alive-and-ours at reap (identity mismatch) and is never signalled —
    only the genuinely-ours straggler is reaped."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    # 200 is still ours (reaped); 300 was reused by the OS for an unrelated process.
    host = _RecordingHost(
        alive={200, 300}, descendants_map={100: [200, 300]}, ignore_terminate={200}, reused={300}
    )
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=0, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.terminated == [200]  # 300 never touched — its identity no longer matches
    assert host.force_killed == [200]
    events = _lifecycle_lines(adapter)
    assert events[0]["event"] == "straggler-reap"
    assert events[0]["pids"] == [200]


def test_kill_wedged_escalation_also_force_kills_harvested_descendants(tmp_path, monkeypatch):
    """A wedged window (outlives grace) force-kills the re-read pane pids AND every
    harvested descendant still alive-and-ours — the setsid child the pane-pid
    escalation alone would miss. A descendant that no longer reads alive-and-ours (a
    reused/gone pid) is skipped."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    # pane root 100 (re-read at escalation) + harvested descendants 200 (still
    # alive-and-ours) and 300 (gone → not alive_and_ours, must be skipped).
    host = _RecordingHost(alive={100, 200}, descendants_map={100: [200, 300]})
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=99, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.force_killed == [100, 200]  # 300 skipped: not alive_and_ours
    assert mux.kill_windows == 2
    events = _lifecycle_lines(adapter)
    assert [e["event"] for e in events] == ["kill-escalated", "kill-outcome"]
    assert events[0]["pids"] == [100]
    assert events[1]["alive"] is True
    assert events[1]["escalated"] is True


def test_kill_wedged_escalation_never_force_kills_identity_none_descendant(tmp_path, monkeypatch):
    """A wedged window must NOT force-kill a harvested descendant whose recorded
    identity is None: alive_and_ours(pid, None) degrades to bare is_alive, so a
    reused pid would pass — the ProcessHost contract forbids force-killing it. Only
    the pane pid (pinned by the live window) and the identity-confirmed descendant
    are struck."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    # 200 is identity-confirmed (force-killed); 400 is alive but unconfirmable
    # (identity None) → must be left untouched even under the wedged escalation.
    host = _RecordingHost(
        alive={100, 200, 400}, descendants_map={100: [200, 400]}, no_identity={400}
    )
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=99, pids=[100])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.force_killed == [100, 200]  # 400 refused: None identity
    assert 400 not in host.force_killed


def test_kill_strikes_window_before_reraising_bad_host_override(tmp_path, monkeypatch):
    """The process-host lookup now precedes the first strike; an explicit-but-bogus
    BMAD_LOOP_PROCESS_HOST must still raise loudly (never silently mis-signal), but
    the window must not be left alive behind the raise — kill_window fires once, then
    ProcessHostError propagates and the harvest is never reached."""
    from bmad_loop.process_host import ProcessHostError, get_process_host

    monkeypatch.setenv("BMAD_LOOP_PROCESS_HOST", "bogus-host-name")
    get_process_host.cache_clear()
    mux = _TeardownMux(survives_kills=0)
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    try:
        with pytest.raises(ProcessHostError):
            adapter.kill(_kill_handle())
        assert mux.kill_windows == 1  # struck once before the raise
        assert mux.pane_pid_reads == 0  # never reached the harvest
    finally:
        get_process_host.cache_clear()


def test_kill_escalates_to_pane_pid_force_kill(tmp_path, monkeypatch):
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    host = _RecordingHost()
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=99, pids=[4242])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.force_killed == [4242]
    assert mux.kill_windows == 2  # first strike + post-escalation re-kill
    events = _lifecycle_lines(adapter)
    assert [e["event"] for e in events] == ["kill-escalated", "kill-outcome"]
    assert events[0]["pids"] == [4242]
    assert events[0]["liveness_unknown"] is False  # every poll answered "alive" (DW-454)
    assert events[1]["alive"] is True  # honest outcome: the window survived even the escalation
    assert events[1]["escalated"] is True


@pytest.mark.parametrize(
    ("faulty_polls", "expected"),
    [({"last"}, True), ({"first"}, False)],
    ids=["last-poll-raised", "earlier-poll-raised"],
)
def test_kill_escalated_flags_liveness_unknown_from_last_poll(
    tmp_path, monkeypatch, faulty_polls, expected
):
    """DW-454: `kill-escalated` says whether the poll that sent the kill to
    escalation could answer. Only the LAST poll counts — its "not dead" reading
    is what escalated; an earlier fault followed by a clean "alive" is known.
    The escalation itself proceeds either way (unknown is not dead).

    Ablation: pin `liveness_unknown=False` (or drop the reset on a clean poll)
    and one of the two cases fails."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    host = _RecordingHost()
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=99, pids=[4242])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    polls = {"n": 0}

    def poll(handle):
        # two polls inside the grace, then the post-escalation outcome probe
        polls["n"] += 1
        which = {1: "first", 2: "last"}.get(polls["n"])
        if polls["n"] == 2:
            clock["t"] += 1.0  # the second poll lands past the grace deadline
        if which in faulty_polls:
            raise MultiplexerError("tmux hang")
        return True

    adapter._window_listed = poll
    adapter.kill(_kill_handle())
    assert host.force_killed == [4242]  # escalation proceeded
    (escalated,) = [e for e in _lifecycle_lines(adapter) if e["event"] == "kill-escalated"]
    assert escalated["liveness_unknown"] is expected


def test_kill_degrades_when_backend_offers_no_pids(tmp_path, monkeypatch):
    """A herdr-shaped backend inherits the seam default [] — the escalation
    degrades to the re-kill + breadcrumb, force-killing nothing."""
    monkeypatch.setattr(generic, "KILL_POLL_S", 0)
    host = _RecordingHost()
    monkeypatch.setattr(generic, "get_process_host", lambda: host)
    mux = _TeardownMux(survives_kills=99, pids=())
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0.05)
    adapter.kill(_kill_handle())
    assert host.force_killed == []
    assert mux.kill_windows == 2
    events = _lifecycle_lines(adapter)
    assert [e["event"] for e in events] == ["kill-escalated", "kill-outcome"]
    assert events[0]["pids"] == []


def test_kill_grace_zero_is_the_legacy_single_strike(tmp_path):
    mux = _TeardownMux(survives_kills=99, pids=[4242])
    adapter = make_adapter(tmp_path, mux=mux, teardown_grace_s=0)
    adapter.kill(_kill_handle())
    assert mux.kill_windows == 1
    assert mux.liveness_probes == 0
    assert mux.pane_pid_reads == 0
    assert _lifecycle_lines(adapter) == []


# ----------------------------------------------- GenericDevAdapter (B1/B7)
#
# Alex's generic bmad-dev-auto skill writes no result.json; this adapter
# synthesizes the legacy result dict from the spec it leaves on disk, on the
# Stop event, via devcontract. These exercise that override in isolation.


class _UnitMux:
    """Mux stand-in for the unit tests: the session is alive, nothing else exists.

    These tests stub `_window_alive`, so before #489 they never touched `self.mux`
    at all and the module docstring's "unit tests need no tmux" held by accident.
    The crash path now asks `has_session` for its diagnosis, which without this
    would reach the HOST multiplexer — a real subprocess (~130ms) answering False
    for a tmp_path session that never existed, scoring every crash test
    `session_vanished` and writing a breadcrumb. Answering True keeps each test on
    the side of the distinction it was written for: the CLI exited.
    """

    def __init__(self, screen=""):
        self.sent: list[tuple[str, str]] = []
        # What `capture_pane` reports as the visible screen (DW-350). Clean by
        # default, so every stall test not about parked prompts nudges as before.
        self.screen = screen
        self.captures: list[str] = []

    def has_session(self, name):
        return True

    def has_registry_namespace(self):
        # tmux-shaped: the shared-registry ownership gate (#729) stays out.
        return False

    def send_text(self, window_id, text):
        # The contract/stall nudges reach the mux too; recording them keeps that
        # off the host binary as well, which is the same promise as has_session.
        self.sent.append((window_id, text))

    def capture_pane(self, window_id):
        # The stall gate's screen read at grace expiry (DW-350/DW-433), kept off the host
        # binary like the two above.
        self.captures.append(window_id)
        return self.screen


def make_dev_adapter(tmp_path, profile_name="claude", policy=None, mux=None):
    impl = tmp_path / "impl"
    impl.mkdir()
    # project root == tmp_path so rebased(spec.cwd=tmp_path) is a no-op: these
    # unit tests exercise _result_json in place, where cwd == the project root.
    paths = ProjectPaths(
        project=tmp_path,
        implementation_artifacts=impl,
        planning_artifacts=tmp_path / "plan",
    )
    adapter = GenericDevAdapter(
        run_dir=tmp_path / "run",
        policy=policy or Policy(limits=LimitsPolicy()),
        profile=get_profile(profile_name),
        paths=paths,
        mux=mux or _UnitMux(),
    )
    return adapter, impl


def test_artifact_dirs_is_identity_in_place_under_a_nested_repo_root(tmp_path):
    """DW-379/DW-484, `isolation = "none"` beside a nested `repo_root:` override: the
    code root is `<repo>`, while the project (its artifacts, and the session cwd)
    sit at `<repo>/app`. `_artifact_dirs(cwd)` rebases onto that cwd as the mount
    project, which must be the identity in place — the scan searches the project's
    REAL implementation-artifacts dir, and only it.

    Ablation: read the cwd as the code root again (`self.paths.rebased(cwd)`, the
    pre-DW-484 form) and this fails — the primary becomes `<repo>/app/app/...`, with
    the real dir demoted to the fallback."""
    repo = tmp_path / "repo"
    app = repo / "app"
    impl = app / "_bmad-output" / "impl"
    impl.mkdir(parents=True)
    paths = ProjectPaths(
        project=app,
        implementation_artifacts=impl,
        planning_artifacts=app / "_bmad-output" / "plan",
        repo_root=repo,
    )
    adapter = GenericDevAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        paths=paths,
        mux=_UnitMux(),
    )

    assert adapter._artifact_dirs(app) == [impl]


def test_artifact_dirs_never_scans_the_main_checkout_from_a_worktree_mount(tmp_path):
    """DW-484, worktree isolation under a nested `repo_root:`: the session cwd is the
    mount project `<worktree>/app`, so the scan reads the mount's rebased artifacts
    dir and nothing else. The main checkout's dir is never where the session writes;
    a marker another writer drops there after launch would otherwise be read back as
    this session's result.

    Ablation, performed: re-append the configured dir as a fallback and the scan
    lists the main checkout's `impl` second."""
    repo = tmp_path / "repo"
    app = repo / "app"
    impl = app / "_bmad-output" / "impl"
    impl.mkdir(parents=True)
    mount = tmp_path / "wt" / "app"
    paths = ProjectPaths(
        project=app,
        implementation_artifacts=impl,
        planning_artifacts=app / "_bmad-output" / "plan",
        repo_root=repo,
    )
    adapter = GenericDevAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        paths=paths,
        mux=_UnitMux(),
    )

    assert adapter._artifact_dirs(mount) == [(mount / "_bmad-output" / "impl").resolve()]


class _ScriptedWatcher:
    """SignalWatcher stand-in: yields a scripted HookEvent per wait_for call, then
    None. on_call(n) fires before the nth return so a test can flush an on-disk
    artifact between events (mirrors a session writing its spec mid-run)."""

    def __init__(self, events, on_call=None):
        self._events = list(events)
        self._on_call = on_call
        self.calls = 0

    def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
        self.calls += 1
        if self._on_call:
            self._on_call(self.calls)
        return self._events.pop(0) if self._events else None


def _stop_event(task_id, session_id, transcript_path, lineage=None):
    return HookEvent(
        ts=1,
        event="Stop",
        task_id=task_id,
        session_id=session_id,
        transcript_path=transcript_path,
        path=Path("x"),
        lineage=lineage,
    )


def _dev_handle(launched_ns=0) -> SessionHandle:
    return SessionHandle(task_id="3-1-dev-1", native_id="@1", launched_ns=launched_ns)


def _dev_spec(tmp_path, story_key="3-1") -> SessionSpec:
    return SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": story_key},
    )


def test_generic_dev_synthesizes_done_spec(tmp_path):
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented the thing.\n"
    )
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["workflow"] == "auto-dev"
    assert rj["status"] == "done"
    assert rj["baseline_commit"] == "abc123"  # mapped from baseline_revision
    assert rj["story_key"] == "3-1"
    assert rj["escalations"] == []
    assert "dw_ids" not in rj  # a normal story exports no BMAD_LOOP_DW_IDS


def test_generic_dev_bundle_stamps_dw_ids_from_env(tmp_path):
    # The orchestrator exports the bundle's owned dw ids; the generic skill never
    # authors them. The adapter stamps them onto the synthesized result, tolerant
    # of whitespace in the env value (e.g. a hand-set or hook-rewritten "DW-1, DW-2").
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-dw-bundle.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nResolved the bundle.\n"
    )
    spec = SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto bundle",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "dw-bundle", "BMAD_LOOP_DW_IDS": "DW-1, DW-2"},
    )
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["dw_ids"] == ["DW-1", "DW-2"]


def test_generic_dev_dw_ids_none_env_does_not_crash(tmp_path):
    # A misbehaving plugin/hook could set BMAD_LOOP_DW_IDS to None instead of
    # deleting it; synthesis must not crash (it would false-stall a completed
    # session), and emits no dw ids.
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented the thing.\n"
    )
    spec = SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1", "BMAD_LOOP_DW_IDS": None},
    )
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["status"] == "done"
    assert "dw_ids" not in rj


def test_generic_dev_finds_spec_in_worktree(tmp_path):
    # Under worktree isolation the skill runs with cwd set to the worktree and
    # leaves its terminal spec in the worktree's rebased implementation-artifacts
    # dir, not the main checkout's. The adapter must search the cwd-rebased dir or
    # it false-stalls a story that actually completed (and rolls it back).
    impl = tmp_path / "_bmad-output" / "impl"
    impl.mkdir(parents=True)  # configured main-repo dir, left empty
    paths = ProjectPaths(
        project=tmp_path,
        implementation_artifacts=impl,
        planning_artifacts=tmp_path / "_bmad-output" / "plan",
    )
    adapter = GenericDevAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        paths=paths,
    )

    wt = tmp_path / "wt"
    wt_impl = wt / "_bmad-output" / "impl"
    wt_impl.mkdir(parents=True)
    (wt_impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented the thing.\n"
    )

    rj = adapter._result_json(_dev_handle(), _dev_spec(wt), wait=False)
    assert rj is not None and rj["status"] == "done"

    # Genuinely cwd-driven: pointed at the main checkout (empty dir), nothing is found.
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None


def test_generic_dev_blocked_spec_is_critical(tmp_path):
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: blocked\n---\n\n## Auto Run Result\n\nStatus: blocked\nUnclear intent.\n"
    )
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "blocked"
    assert rj["escalations"][0]["severity"] == "CRITICAL"


def test_generic_dev_finds_no_spec_fallback(tmp_path):
    """The no-spec fallback has frontmatter status but no `## Auto Run Result`
    heading, so it is located by filename rather than content."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "bmad-dev-auto-result-unclear-1234.md").write_text(
        "---\nstatus: blocked\n---\n\n# BMad Dev Auto Result\n\n"
        "Status: blocked\nBlocking condition: unclear intent\n"
    )
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "blocked"
    assert rj["escalations"][0]["type"] == "blocked"


def test_generic_dev_fallback_done_marker_frontmatter_only(tmp_path):
    """The workflow completion contract instructs exactly this shape: a
    ``bmad-dev-auto-result-*.md`` with ``status: done`` frontmatter and no
    ``## Auto Run Result`` heading. It must be located by filename prefix and
    synthesize a done result."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "bmad-dev-auto-result-1-1-tea.automate-1.md").write_text(
        "---\nstatus: done\n---\n\nCompletion signal; artifacts live elsewhere.\n"
    )
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "done"


def test_scan_readback_non_utf8_spec_returns_none(tmp_path):
    """The scan-path twin of the stories read-back guard: a binary/truncated spec
    (or a torn glimpse of one still being written) degrades to a result-less
    read-back on the Stop path too, so the session nudges/stalls instead of
    crashing the run. find_result_artifact's `except OSError` never caught this."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_bytes(_BAD_UTF8)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None


def test_scan_readback_non_utf8_fallback_marker_returns_none(tmp_path):
    """The fallback marker is name-matched, so it reaches synthesize_result unread."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "bmad-dev-auto-result-3-1-dev-1.md").write_bytes(_BAD_UTF8)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None


def test_generic_dev_ignores_pre_launch_artifact(tmp_path, monkeypatch):
    """A spec left by a prior cycle (mtime below the launch floor) is not this
    session's output and must not be read as a stale completion."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)  # don't sit out the await grace
    spec = impl / "spec-old.md"
    spec.write_text("---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n")
    floor = spec.stat().st_mtime_ns + 1_000_000_000  # 1s after the file's mtime
    assert adapter._result_json(_dev_handle(floor), _dev_spec(tmp_path), wait=True) is None


def test_generic_dev_result_json_polls_until_artifact_flushed(tmp_path, monkeypatch):
    """wait=True must briefly await a spec that isn't flushed the instant the Stop
    event fires, rather than reading once and mis-reporting a live run as stalled."""
    adapter, impl = make_dev_adapter(tmp_path)
    spec_file = impl / "spec-3-1-foo.md"
    calls = {"n": 0}

    def delayed_find(artifacts, *, since_ns, name_pattern=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return None  # not yet flushed to disk
        spec_file.write_text("---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n")
        return spec_file

    monkeypatch.setattr(generic.devcontract, "find_result_artifact", delayed_find)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)  # spin without real sleeps
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj is not None and rj["status"] == "done"
    assert calls["n"] >= 3  # it polled rather than giving up on the first miss


# ------------------------------- GenericDevAdapter stories-mode read-back
#
# Under folder+id dispatch (BMAD_LOOP_SPEC_FOLDER set), the adapter resolves the
# story spec deterministically at <spec-folder>/stories/<id>-*.md instead of the
# mtime-floor scan.


def _stories_spec(tmp_path, story_key="1", spec_folder="epic") -> SessionSpec:
    return SessionSpec(
        task_id="1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto Spec folder: epic. Story id: 1.",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": story_key, "BMAD_LOOP_SPEC_FOLDER": spec_folder},
    )


def _write_story_spec(tmp_path, story_key, slug, body, spec_folder="epic") -> Path:
    d = tmp_path / spec_folder / "stories"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{story_key}-{slug}.md"
    p.write_text(body, encoding="utf-8")
    return p


def test_stories_readback_resolves_by_id_not_mtime_scan(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    # a stray, NEWER artifact in the impl dir would win the mtime scan — the
    # stories path must ignore it entirely (never call find_result_artifact).
    (impl / "spec-stray.md").write_text(
        "---\nstatus: done\nbaseline_revision: straybase\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    _write_story_spec(
        tmp_path,
        "1",
        "foo",
        "---\nstatus: done\nbaseline_revision: story1base\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n",
    )

    def boom(*a, **k):
        raise AssertionError("stories mode must not call the mtime scan")

    monkeypatch.setattr(generic.devcontract, "find_result_artifact", boom)
    rj = adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True)
    assert rj["status"] == "done"
    assert rj["story_key"] == "1"
    assert rj["baseline_commit"] == "story1base"  # the story spec, not the stray


def test_stories_readback_anchors_on_the_project_under_a_nested_repo_root(tmp_path):
    """DW-379/DW-484: `BMAD_LOOP_SPEC_FOLDER` is project-relative and
    `StoriesEngine._stories_folder` joins it on the project, so with a nested
    `repo_root` (the code root `<repo>`, the project and session cwd `<repo>/app`)
    the read-back must look under `<cwd>/<folder>` — the same place the engine
    reads. A decoy at `<cwd>/app/<folder>` (where re-joining the project's offset
    onto the cwd lands) and one in the outer tree separate the anchors by value.

    Ablation: anchor a relative folder on
    `rebased_project(project, repo_root, spec.cwd)` again (the pre-DW-484 reading
    of the cwd as the code root) and this reddens on the nested decoy's baseline."""
    repo = tmp_path / "repo"
    app = repo / "app"
    impl = app / "_bmad-output" / "impl"
    impl.mkdir(parents=True)
    adapter = GenericDevAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        paths=ProjectPaths(
            project=app,
            implementation_artifacts=impl,
            planning_artifacts=app / "_bmad-output" / "plan",
            repo_root=repo,
        ),
        mux=_UnitMux(),
    )
    done = "---\nstatus: done\nbaseline_revision: {}\n---\n\n## Auto Run Result\n\nStatus: done\n"
    _write_story_spec(app, "1", "real", done.format("projectbase"))
    _write_story_spec(repo, "1", "decoy", done.format("outerbase"))
    _write_story_spec(app / "app", "1", "decoy", done.format("nestedbase"))

    rj = adapter._result_json(_dev_handle(), _stories_spec(app), wait=True)

    assert rj is not None and rj["baseline_commit"] == "projectbase"


def test_stories_readback_sentinel_is_blocked_escalation(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    _write_story_spec(
        tmp_path,
        "1",
        "unresolved",
        "---\nstatus: blocked\n---\n\n## Auto Run Result\n\n"
        "Status: blocked\nBlocking condition: story already blocked\n",
    )
    rj = adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True)
    assert rj is not None and rj["status"] == "blocked"
    crits = [e for e in rj["escalations"] if str(e.get("severity", "")).upper() == "CRITICAL"]
    assert crits, "a blocked sentinel must synthesize a CRITICAL escalation"


def test_stories_readback_stale_spec_below_launch_floor_returns_none(tmp_path):
    """A1: a terminal spec whose mtime predates the session launch is a stale prior
    artifact (the dev's `done` a follow-up review session re-opens), not this
    session's output — it must NOT read as completed. Mirrors the mtime-scan path's
    `since_ns` floor. Without the floor this returns `completed:done` for a review
    that produced nothing."""
    adapter, _ = make_dev_adapter(tmp_path)
    spec = _write_story_spec(
        tmp_path, "1", "foo", "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    # launch AFTER the spec was written → the spec is stale for this session
    launched = spec.stat().st_mtime_ns + 1
    handle = _dev_handle(launched_ns=launched)
    assert adapter._result_json(handle, _stories_spec(tmp_path), wait=False) is None
    # a re-write at/after the floor is this session's output → read normally
    spec.write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\nreviewed.\n",
        encoding="utf-8",
    )
    import os

    os.utime(spec, ns=(launched + 1_000, launched + 1_000))
    rj = adapter._result_json(handle, _stories_spec(tmp_path), wait=False)
    assert rj is not None and rj["status"] == "done"


def test_stories_readback_ambiguous_returns_none_without_waiting(tmp_path):
    """A2: >1 file matching `<id>-*.md` is an anomaly no wait can collapse. The
    read-back returns None promptly (rather than burning the full grace) — the
    engine's next _pick_next re-classifies AMBIGUOUS into an actionable wedge."""
    adapter, _ = make_dev_adapter(tmp_path)
    _write_story_spec(tmp_path, "1", "foo", "---\nstatus: done\n---\n\ndone\n")
    _write_story_spec(tmp_path, "1", "bar", "---\nstatus: done\n---\n\ndone\n")  # 2nd match
    start = time.monotonic()
    # wait=True would normally poll up to RESULT_GRACE_S; AMBIGUOUS must short-circuit
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True) is None
    assert time.monotonic() - start < generic.RESULT_GRACE_S / 2


def test_stories_readback_non_terminal_returns_none(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    # a died-mid-flight ready-for-dev (no plan-halt) is not a terminal result
    _write_story_spec(tmp_path, "1", "foo", "---\nstatus: ready-for-dev\n---\n\nplanned only\n")
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=False) is None


def test_stories_readback_plan_halt_is_successful_terminal(tmp_path):
    # BMAD_LOOP_PLAN_HALT flips the SAME ready-for-dev spec into a successful,
    # plan-marked terminal (the leg-1 plan is done, awaiting implementation).
    adapter, _ = make_dev_adapter(tmp_path)
    _write_story_spec(
        tmp_path,
        "1",
        "foo",
        "---\nstatus: ready-for-dev\nbaseline_revision: planbase\n---\n\nplan\n",
    )
    spec = _stories_spec(tmp_path)
    spec.env["BMAD_LOOP_PLAN_HALT"] = "1"
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj is not None
    assert rj["status"] == "ready-for-dev"
    assert rj["plan_halt"] is True
    assert rj["escalations"] == []
    assert rj["baseline_commit"] == "planbase"


def test_generic_dev_result_json_no_wait_reads_once(tmp_path, monkeypatch):
    """wait=False keeps the read-once behavior: no polling, immediate None."""
    adapter, _ = make_dev_adapter(tmp_path)
    calls = {"n": 0}

    def find(artifacts, *, since_ns, name_pattern=None):
        calls["n"] += 1
        return None

    monkeypatch.setattr(generic.devcontract, "find_result_artifact", find)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None
    assert calls["n"] == 1


# ------------------------------- result-less-Stop diagnostics (#149)
#
# When a Stop's artifact read-back gives up empty, the adapter appends a
# {ts, verdict, detail} line to tasks/<task_id>/resultless-stops.jsonl so the
# WHY of a nudge/stall (issue #149's undiagnosable trigger) is readable
# straight from the run dir.


def _breadcrumbs(adapter, task_id="3-1-dev-1"):
    path = adapter.tasks_dir / task_id / "resultless-stops.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_resultless_stop_breadcrumb_explains_non_recursive_artifact_scan(tmp_path, monkeypatch):
    """A nested result is outside the legacy scan, so the breadcrumb must say so."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    nested = impl / "stories"
    nested.mkdir()
    (nested / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n",
        encoding="utf-8",
    )

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert str(impl) in crumb["detail"]
    assert "subdirectories are not searched" in crumb["detail"]
    # The nested file itself is named (#780) — the clause above is unconditional on
    # every unpinned no-artifact, so only this line proves the fixture matters.
    assert str(nested / "spec-3-1-foo.md") in crumb["detail"]
    assert "never read back" in crumb["detail"]


def test_resultless_stop_breadcrumb_names_nested_frontmatter_candidate(tmp_path, monkeypatch):
    """A marker-less nested spec finalized to a terminal frontmatter would have been
    a #224 candidate directly under the dir, so it is named too."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    nested = impl / "stories"
    nested.mkdir()
    (nested / "spec-3-1-foo.md").write_text("---\nstatus: done\n---\n\n# Story\n", encoding="utf-8")

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert str(nested / "spec-3-1-foo.md") in crumb["detail"]


def test_resultless_stop_breadcrumb_ignores_stale_nested_spec(tmp_path, monkeypatch):
    """The nested probe keeps the launch floor: a spec older than the session is a
    prior run's artifact, not a hint about this one."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    nested = impl / "stories"
    nested.mkdir()
    stale = nested / "spec-3-1-foo.md"
    stale.write_text(_DONE_SPEC, encoding="utf-8")
    launched = stale.stat().st_mtime_ns + 1_000
    os.utime(stale, ns=(launched - 1_000, launched - 1_000))

    assert adapter._result_json(_dev_handle(launched), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert "subdirectories are not searched" in crumb["detail"]
    assert str(stale) not in crumb["detail"]
    assert "never read back" not in crumb["detail"]


def test_resultless_stop_breadcrumb_does_not_follow_symlinked_subdir(tmp_path, monkeypatch):
    """A linked folder is not one level down — it may point anywhere — so the probe
    leaves it alone, like every other artifact walk."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "spec-3-1-foo.md").write_text(_DONE_SPEC, encoding="utf-8")
    try:
        (impl / "stories").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert "spec-3-1-foo.md" not in crumb["detail"]


def test_resultless_stop_breadcrumb_reports_nested_probe_fault(tmp_path, monkeypatch):
    """A probe that could not list the dir says so instead of reading as "nothing
    nested"."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.devcontract,
        "find_nested_result_hints",
        lambda d, *, since_ns: ([], "PermissionError: denied"),
    )

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert "subdirectory probe failed: PermissionError: denied" in crumb["detail"]


def test_nested_result_never_harvested(tmp_path, monkeypatch):
    """HARD CONSTRAINT (#780): a nested hit is named, never read back as a result —
    not on a Stop, not on the crash path."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    nested = impl / "stories"
    nested.mkdir()
    (nested / "spec-3-1-foo.md").write_text(_DONE_SPEC, encoding="utf-8")

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None
    assert _breadcrumbs(adapter) == []  # wait=False never probes nor crumbs
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None


def test_resultless_stop_breadcrumb_stories_pending(tmp_path, monkeypatch):
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "pending"
    stories_dir = tmp_path / "epic" / "stories"
    assert crumb["detail"] == (
        f"no 1-*.md directly under {stories_dir} (subdirectories are not searched)"
    )


def test_resultless_stop_breadcrumb_stories_ambiguous(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    _write_story_spec(tmp_path, "1", "foo", "---\nstatus: done\n---\n\ndone\n")
    _write_story_spec(tmp_path, "1", "bar", "---\nstatus: done\n---\n\ndone\n")
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "ambiguous"
    assert "2 specs" in crumb["detail"]


def test_resultless_stop_breadcrumb_stories_stale_mtime(tmp_path, monkeypatch):
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec = _write_story_spec(
        tmp_path, "1", "foo", "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    handle = _dev_handle(launched_ns=spec.stat().st_mtime_ns + 1)
    assert adapter._result_json(handle, _stories_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "stale-mtime"
    assert "predates session launch" in crumb["detail"]


def test_resultless_stop_breadcrumb_stories_not_terminal(tmp_path, monkeypatch):
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    _write_story_spec(tmp_path, "1", "foo", "---\nstatus: ready-for-dev\n---\n\nplanned only\n")
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "not-terminal"
    assert "'ready-for-dev'" in crumb["detail"]


@pytest.mark.parametrize("wait", [True, False], ids=["stop-readback", "one-shot"])
def test_stories_readback_stat_fault_is_not_stale_mtime(tmp_path, monkeypatch, wait):
    """DW-457: a stat fault on the resolved story spec still reads as no result,
    but is recorded as the fault it is — `stat-failed` with the error, never the
    `stale-mtime` ("predates session launch") answer. The Stop read-back files it
    as its give-up verdict; the one-shot wait=False read (`_final`, the dead-window
    reconcile), silent before, writes `spec-readback-failed`.

    Ablation: drop the `_note_spec_read_fault` call and both rows fail."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(
        tmp_path, "1", "foo", "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )

    def stat_fault(spec_path, launched_ns):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(adapter, "_written_this_session", stat_fault)
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=wait) is None
    error = "PermissionError: [Errno 13] Permission denied"
    if wait:
        (crumb,) = _breadcrumbs(adapter)
        assert crumb["verdict"] == "stat-failed"
        assert crumb["detail"] == f"{story}: {error}"
        assert _lifecycle_events(adapter, "spec-readback-failed") == []
    else:
        assert _breadcrumbs(adapter) == []  # wait=False stays compare-only there
        (crumb,) = _lifecycle_events(adapter, "spec-readback-failed")
        assert (crumb["reason"], crumb["spec"], crumb["error"]) == (
            "stat-failed",
            str(story),
            error,
        )


@pytest.mark.parametrize("wait", [True, False], ids=["stop-readback", "one-shot"])
def test_stories_readback_undecodable_spec_is_not_not_terminal(tmp_path, monkeypatch, wait):
    """DW-457: an undecodable story spec still reads as no result, but is recorded
    as `unreadable-spec` with the decode error, not as a spec with "no terminal
    status" — in the Stop read-back's give-up record, and (silent before) as
    `spec-readback-failed` on the one-shot read. A genuinely non-terminal spec
    keeps `not-terminal` (`test_resultless_stop_breadcrumb_stories_not_terminal`)
    and writes no lifecycle crumb (the healthy row below).

    synthesize_result re-reads the resolved spec as UTF-8, and resolve_story_spec
    classifies an undecodable spec (or a torn glimpse of one still being written)
    PRESENT with status "", so the read-back must degrade to a result-less poll and
    never crash on the very state the engine is designed to wedge-and-pause on at
    the next pick.

    Ablation: drop the `_spec_read_fault` re-read or the `_note_spec_read_fault`
    call and the fault rows fail."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    d = tmp_path / "epic" / "stories"
    d.mkdir(parents=True, exist_ok=True)
    (d / "1-slug.md").write_bytes(_BAD_UTF8)
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=wait) is None
    if wait:
        (crumb,) = _breadcrumbs(adapter)
        assert crumb["verdict"] == "unreadable-spec"
        assert crumb["detail"].startswith(f"{d / '1-slug.md'}: UnicodeDecodeError: ")
    else:
        (crumb,) = _lifecycle_events(adapter, "spec-readback-failed")
        assert crumb["reason"] == "unreadable-spec"
        assert crumb["error"].startswith("UnicodeDecodeError: ")

    # healthy: a readable non-terminal spec is `not-terminal` and crumbs nothing
    root = tmp_path / "healthy"
    root.mkdir()
    healthy, _ = make_dev_adapter(root)
    _write_story_spec(root, "1", "foo", "---\nstatus: in-review\n---\n\nwip\n")
    assert healthy._result_json(_dev_handle(), _stories_spec(root), wait=wait) is None
    assert _lifecycle_events(healthy, "spec-readback-failed") == []
    if wait:
        (crumb,) = _breadcrumbs(healthy)
        assert crumb["verdict"] == "not-terminal"


def test_resultless_stop_breadcrumb_base_no_result_json(tmp_path):
    adapter = GenericTmuxAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
    )
    assert adapter._await_result("3-1-dev-1", grace_s=0.0) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-result-json"
    assert "result.json" in crumb["detail"]


def test_resultless_stop_breadcrumb_base_malformed_result_json(tmp_path, monkeypatch):
    """DW-451: a present result.json the read-back refuses still awaits to None,
    but the give-up record says `malformed-result-json` with the refusal instead
    of reading as a document never written — one record per give-up, however
    many polls saw it.

    Ablation: record every give-up as `no-result-json` and this fails."""
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter = make_adapter(tmp_path, mux=_UnitMux())
    path = adapter.tasks_dir / "3-1-dev-1" / "result.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    assert adapter._await_result("3-1-dev-1", grace_s=0.05) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "malformed-result-json"
    assert crumb["detail"].startswith(f"{path}: JSONDecodeError: ")


def test_final_readback_crumbs_a_refused_result_json(tmp_path):
    """DW-451, the wait=False read `_final` makes: a refused document keeps the
    fallback verdict (unchanged) and leaves one `result-json-refused` crumb;
    absent and valid documents leave none.

    Ablation: drop the crumb in `_ResultFileMixin._result_json` and the
    refused row fails."""
    adapter = make_adapter(tmp_path, mux=_UnitMux())
    spec = _dev_spec(tmp_path)
    path = adapter.tasks_dir / "3-1-dev-1" / "result.json"
    path.parent.mkdir(parents=True)

    res = adapter._final(_dev_handle(), spec, "crashed", None, None)  # absent
    assert (res.status, res.result_json) == ("crashed", None)
    assert _lifecycle_events(adapter, "result-json-refused") == []

    path.write_text('["not a dict"]')
    res = adapter._final(_dev_handle(), spec, "crashed", None, None)
    assert (res.status, res.result_json) == ("crashed", None)
    (crumb,) = _lifecycle_events(adapter, "result-json-refused")
    assert crumb["error"] == "ValueError: result.json is not a JSON object: list"

    path.write_text('{"clean": true}')
    res = adapter._final(_dev_handle(), spec, "crashed", None, None)
    assert (res.status, res.result_json) == ("completed", {"clean": True})
    assert len(_lifecycle_events(adapter, "result-json-refused")) == 1


def test_resultless_stop_breadcrumb_only_on_stop_readback(tmp_path):
    """wait=False reads (the _final stall/crash re-checks) must not write
    breadcrumbs — only the Stop-event read-back diagnoses a result-less Stop."""
    adapter, _ = make_dev_adapter(tmp_path)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None
    assert adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=False) is None
    assert _breadcrumbs(adapter) == []


def test_resultless_stop_breadcrumb_write_failure_is_swallowed(tmp_path):
    """The breadcrumb is best-effort observability: an unwritable tasks dir
    must never break the completion loop."""
    adapter, _ = make_dev_adapter(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the tasks dir should be")
    adapter.tasks_dir = blocker / "tasks"  # any write under it raises OSError
    adapter._note_resultless_stop("3-1-dev-1", "pending", "detail")  # must not raise


def test_resultless_stop_breadcrumb_surrogate_detail_is_swallowed(tmp_path):
    """The other half of the same promise: a lone surrogate must not escape
    `_append_diag_jsonl` either, and it is NOT an OSError like the sibling above.

    `ensure_ascii=False` leaves the surrogate in the dumped str, so it reaches the
    UTF-8 encode inside `fh.write` as a UnicodeEncodeError — a ValueError, which
    the pre-#380 `except OSError` did not name. "/tmp/bad\\udcff.md" is exactly the
    shape a POSIX filename holding a non-UTF-8 byte takes once the filesystem API
    surrogate-escapes it, and six `_note_resultless_stop` call sites interpolate
    such a path straight into `detail`.

    NOT codec-conditional, and must never grow a locale skipif: the fault is an
    ENCODE to UTF-8, pinned by `encoding="utf-8"` in `path.open`, so a lone
    surrogate is unencodable on every host whatever that host's locale decodes.

    Ablation: narrow the guard back to `except OSError:` and this fails alone, on
    the UnicodeEncodeError escaping the writer.
    """
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._note_resultless_stop("3-1-dev-1", "pending", "/tmp/bad\udcff.md")  # must not raise

    # Dropped, not written — and that absence is the anti-vacuity half. "Did not
    # raise" alone would pass just as well if the encode had never failed; the
    # missing line is what proves the fault fired and the widened guard ate it.
    assert _breadcrumbs(adapter) == []

    # ...and the swallow left the writer usable for the next breadcrumb.
    adapter._note_resultless_stop("3-1-dev-1", "pending", "plain")
    assert [crumb["detail"] for crumb in _breadcrumbs(adapter)] == ["plain"]


def test_generic_dev_disables_nudges(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    assert adapter._stop_nudges == 0


def test_wait_for_completion_skips_transcriptless_subagent_stop(tmp_path):
    """Copilot (subagent_stop_without_transcript) fires agentStop for each subagent
    turn with an empty transcriptPath and a tool-use session id. The dev stage runs
    0 nudges, so without filtering that first subagent Stop would stall the run
    outright (the v0.7.0 Copilot regression). It must be ignored, and the main
    session's later turn-end must drive completion."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="copilot")
    assert adapter._stop_nudges == 0  # dev: a result-less *main* Stop is a real stall

    def flush_terminal_spec(call_n):
        # the spec lands only after the (ignored) subagent Stop — exactly as the main
        # session writes it on its own turn-end, not on the subagent's premature one
        if call_n == 2:
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _stop_event("3-1-dev-1", "toolu_bdrk_subagent", None),  # subagent: ignored
            _stop_event("3-1-dev-1", "main-sess", "/run/events.jsonl"),  # main turn-end
        ],
        on_call=flush_terminal_spec,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert result.transcript_path == "/run/events.jsonl"  # main's path, not empty
    assert result.session_id == "main-sess"  # the subagent's toolu_ id is never recorded


def _agy_stop(session_id, transcript_path, fully_idle):
    return HookEvent(
        ts=1,
        event="Stop",
        task_id="3-1-dev-1",
        session_id=session_id,
        transcript_path=transcript_path,
        path=Path("x"),
        fully_idle=fully_idle,
    )


def test_wait_for_completion_skips_a_fully_idle_false_yield_stop(tmp_path):
    """DW-548 (pinned on agy 1.4.9): a parent that spawns a foreground subagent
    fires Stop with `fullyIdle: false` while it yields, then Stop with
    `fullyIdle: true` when it really finishes. The yield is no turn end. The
    terminal spec is already on disk here, so a yield read as a turn end would
    complete on the first event; the session must complete on the FINAL Stop,
    and the yield is journaled once with its count.

    Ablation, performed: delete the `fully_idle is False` branch in the wait
    loop and this fails — the result completes on the yield, with its transcript."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _agy_stop("agy-parent", "/yield.jsonl", False),
            _agy_stop("agy-parent", "/yield.jsonl", False),
            _agy_stop("agy-parent", "/final.jsonl", True),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-parent"
    assert result.transcript_path == "/final.jsonl"
    assert adapter.watcher.calls == 3  # completion waited for the final Stop
    yields = [e for e in _lifecycle_lines(adapter) if e["event"] == "hook-stop-yield-ignored"]
    assert yields == [
        {
            "ts": yields[0]["ts"],
            "event": "hook-stop-yield-ignored",
            "session_id": "agy-parent",
            "ignored_so_far": 1,
        }
    ]


def test_a_lone_fully_idle_false_stop_never_completes(tmp_path, monkeypatch):
    """DW-548: a yield Stop with no final Stop after it leaves the session
    running, so it takes the timeout path with no stop seen, and the yield count
    is on the `timeout-fired` crumb where an operator looks.

    Ablation, performed: delete the `fully_idle is False` branch and this fails
    — the yield sets stop_seen, and the result-less Stop ends the dev session as
    stalled instead of timing out."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0

    def advance(call_n):
        if call_n > 1:
            clock["mono"] += 1000.0

    adapter.watcher = _ScriptedWatcher(
        [_agy_stop("agy-parent", None, False)],
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))

    assert result.status == "timeout"
    assert result.stop_seen is False
    assert result.session_id == "agy-parent"  # the session's own event: tracked
    (fired,) = _lifecycle_events(adapter, "timeout-fired")
    assert fired["stop_yields_ignored"] == 1


_AGY_MARKER = ".system_generated/subagents/{session_id}.json"


def _agy_brain(tmp_path, parent="agy-parent", child="agy-child"):
    """A brain store as agy 1.4.9 lays it out: one folder per conversation, the
    parent's holding the spawn marker it wrote for the child. Returns the two
    transcript paths (strings, as a hook reports them)."""
    brain = tmp_path / "brain"
    transcripts = []
    for conv in (parent, child):
        logs = brain / conv / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_text("")
        transcripts.append(str(logs / "transcript_full.jsonl"))
    marker = brain / parent / _AGY_MARKER.format(session_id=child)
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    return transcripts[0], transcripts[1]


def test_spawn_marker_verdict_reads_a_sibling_marker_as_a_child(tmp_path):
    parent_t, child_t = _agy_brain(tmp_path)
    assert generic._spawn_marker_verdict(_AGY_MARKER, "agy-child", child_t) == "child"
    assert generic._spawn_marker_verdict(_AGY_MARKER, "agy-parent", parent_t) == "own"


def test_spawn_marker_verdict_ignores_a_marker_in_the_conversations_own_folder(tmp_path):
    """Only a SIBLING folder's marker names a child: a conversation never spawns
    itself, so its own folder is skipped."""
    parent_t, _ = _agy_brain(tmp_path)
    own = tmp_path / "brain" / "agy-parent" / _AGY_MARKER.format(session_id="agy-parent")
    own.write_text("{}")
    assert generic._spawn_marker_verdict(_AGY_MARKER, "agy-parent", parent_t) == "own"


@pytest.mark.parametrize(
    ("session_id", "transcript"),
    [
        (None, "brain/agy-child/t.jsonl"),
        ("", "brain/agy-child/t.jsonl"),
        ("agy-child", None),
        ("agy-child", ""),
        ("agy-child", "brain/elsewhere/t.jsonl"),  # no ancestor named by the id
        ("..", "brain/../t.jsonl"),
        ("agy-child", "brain/agy-child/t\0.jsonl"),
    ],
)
def test_spawn_marker_verdict_is_unjudged_without_a_conversation_folder(
    tmp_path, session_id, transcript
):
    _agy_brain(tmp_path)
    if transcript:
        transcript = str(tmp_path / transcript)
    assert generic._spawn_marker_verdict(_AGY_MARKER, session_id, transcript) == "unjudged"


def test_spawn_marker_verdict_propagates_a_store_read_fault(tmp_path, monkeypatch):
    """A fault listing the store or statting a marker propagates for the caller
    to crumb; only an absent marker reads as absent."""
    parent_t, _ = _agy_brain(tmp_path)

    def denied(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(generic.os, "scandir", denied)
    with pytest.raises(PermissionError):
        generic._spawn_marker_verdict(_AGY_MARKER, "agy-parent", parent_t)
    monkeypatch.undo()
    monkeypatch.setattr(generic.os, "stat", denied)
    with pytest.raises(PermissionError):
        generic._spawn_marker_verdict(_AGY_MARKER, "agy-parent", parent_t)


# DW-608: the bounded Stop scan. A store folder whose mtime predates the
# session's launch (less `SPAWN_SCAN_SLACK_NS`) cannot be a parent the session
# spawned, so it is remembered as settled and never stat'ed again.


def _age_folder(folder: Path) -> None:
    old = time.time() - 3600.0  # far below launch - SPAWN_SCAN_SLACK_NS (300 s)
    os.utime(folder, (old, old))


def _stat_counter(monkeypatch, target: Path) -> list[int]:
    """Count `os.stat` calls on `target` exactly (the folder, not its marker)."""
    real_stat = os.stat
    calls = [0]

    def counting(path, *args, **kwargs):
        if os.fspath(path) == str(target):
            calls[0] += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(generic.os, "stat", counting)
    return calls


def test_bounded_spawn_marker_verdict_skips_a_folder_older_than_launch(tmp_path):
    """A parent folder older than launch holding the child's marker is not a
    parent this session spawned: settled and skipped, so the Stop reads "own".

    Ablation, performed: drop the `mtime_ns < floor_ns` skip and this fails —
    the old folder's marker reads "child"."""
    _, child_t = _agy_brain(tmp_path)
    _age_folder(tmp_path / "brain" / "agy-parent")
    settled: set[str] = set()
    verdict = generic._spawn_marker_verdict(
        _AGY_MARKER, "agy-child", child_t, since_ns=time.time_ns(), settled=settled
    )
    assert verdict == "own"
    assert settled == {"agy-parent"}


def test_bounded_spawn_marker_verdict_still_reads_a_fresh_folder(tmp_path):
    """A folder created after launch (here: within the slack of it) is checked
    as before, and never settled."""
    _, child_t = _agy_brain(tmp_path)
    settled: set[str] = set()
    verdict = generic._spawn_marker_verdict(
        _AGY_MARKER, "agy-child", child_t, since_ns=time.time_ns(), settled=settled
    )
    assert verdict == "child"
    assert settled == set()


def test_bounded_spawn_marker_verdict_never_stats_a_settled_folder(tmp_path, monkeypatch):
    """The settled index is what makes later Stops cheap: a name already in it
    is skipped before any stat of the folder or its marker."""
    _, child_t = _agy_brain(tmp_path)
    parent = tmp_path / "brain" / "agy-parent"
    _age_folder(parent)
    folder_stats = _stat_counter(monkeypatch, parent)
    since_ns = time.time_ns()
    settled: set[str] = set()
    generic._spawn_marker_verdict(
        _AGY_MARKER, "agy-child", child_t, since_ns=since_ns, settled=settled
    )
    assert folder_stats == [1]
    assert (
        generic._spawn_marker_verdict(
            _AGY_MARKER, "agy-child", child_t, since_ns=since_ns, settled=settled
        )
        == "own"
    )
    assert folder_stats == [1]  # the second call never stat'ed it


def test_bounded_spawn_marker_verdict_propagates_a_folder_stat_fault(tmp_path, monkeypatch):
    """A fault statting a candidate folder propagates for the caller to crumb —
    never read as an old folder, nor as an absent marker; a vanished folder is
    skipped like an absent marker."""
    _, child_t = _agy_brain(tmp_path)
    parent = tmp_path / "brain" / "agy-parent"
    real_stat = os.stat
    fault: list[OSError] = [PermissionError(13, "Permission denied", str(parent))]

    def faulty(path, *args, **kwargs):
        if os.fspath(path) == str(parent):
            raise fault[0]
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(generic.os, "stat", faulty)
    settled: set[str] = set()
    with pytest.raises(PermissionError):
        generic._spawn_marker_verdict(
            _AGY_MARKER, "agy-child", child_t, since_ns=time.time_ns(), settled=settled
        )
    assert settled == set()
    fault[0] = FileNotFoundError(2, "No such file or directory", str(parent))
    verdict = generic._spawn_marker_verdict(
        _AGY_MARKER, "agy-child", child_t, since_ns=time.time_ns(), settled=settled
    )
    assert verdict == "own"
    assert settled == set()


def test_unbounded_spawn_marker_verdict_still_reads_an_old_folder(tmp_path):
    """Called without the index, the scan is unbounded, as before DW-608."""
    _, child_t = _agy_brain(tmp_path)
    _age_folder(tmp_path / "brain" / "agy-parent")
    assert generic._spawn_marker_verdict(_AGY_MARKER, "agy-child", child_t) == "child"
    assert (
        generic._spawn_marker_verdict(_AGY_MARKER, "agy-child", child_t, since_ns=time.time_ns())
        == "child"
    )


def test_wait_loop_stats_an_old_store_folder_on_the_first_stop_only(tmp_path, monkeypatch):
    """Two parent yields then the parent's final Stop, with an unrelated
    conversation older than launch in brain/: the first Stop stats that folder
    once and settles it; later Stops never stat it again, and the verdicts are
    unchanged (the session completes on the parent's final Stop).

    Ablation, performed: pass no `settled` set at the call site and this fails
    — the old folder is stat'ed on every Stop (or not at all, unbounded)."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    parent_t, _ = _agy_brain(tmp_path)
    old = tmp_path / "brain" / "old-conversation"
    (old / ".system_generated").mkdir(parents=True)
    _age_folder(old)
    launched_ns = time.time_ns()  # before the spec: an older one reads as stale
    spec_path = impl / "spec-3-1-foo.md"
    spec_path.write_text("---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n")
    # A Windows mtime comes from a coarser clock than time.time_ns(), so the spec
    # can read as older than the launch and be skipped as stale. Stamp it past it.
    later = launched_ns + _MTIME_TICK_NS
    os.utime(spec_path, ns=(later, later))
    adapter.watcher = _ScriptedWatcher(
        [
            _agy_stop("agy-parent", parent_t, False),
            _agy_stop("agy-parent", parent_t, False),
            _agy_stop("agy-parent", parent_t, True),
        ]
    )
    folder_stats = _stat_counter(monkeypatch, old)

    result = adapter.wait_for_completion(_dev_handle(launched_ns), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-parent"
    assert adapter.watcher.calls == 3
    assert folder_stats == [1]
    assert _lifecycle_events(adapter, "subagent-marker-unreadable") == []


def _agy_child_run(tmp_path, adapter, impl):
    """parent yield -> child yield -> child final -> parent final, with the
    terminal spec already on disk: whichever Stop is first read as a turn end
    completes the session."""
    parent_t, child_t = _agy_brain(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _agy_stop("agy-parent", parent_t, False),
            _agy_stop("agy-child", child_t, False),
            _agy_stop("agy-child", child_t, True),
            _agy_stop("agy-parent", parent_t, True),
        ]
    )
    return parent_t, child_t


def test_wait_for_completion_drops_a_spawned_child_conversations_stop(tmp_path):
    """DW-548 (pinned on agy 1.4.9): a subagent is a sibling conversation whose
    Stops reach the parent's stream unannounced. Its final `fully_idle: true`
    Stop must not complete the parent: the session completes on the PARENT's
    final Stop, with the parent's id and transcript, and the child is journaled
    once however many of its Stops arrive.

    Ablation, performed: delete the spawn-marker branch in the wait loop and
    this fails — the result completes on the child's final Stop, with its id."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    assert adapter.profile.subagent_spawn_marker == _AGY_MARKER
    parent_t, _ = _agy_child_run(tmp_path, adapter, impl)

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-parent"
    assert result.transcript_path == parent_t
    assert adapter.watcher.calls == 4
    ignored = _lifecycle_events(adapter, "subagent-stop-ignored")
    assert ignored == [
        {
            "ts": ignored[0]["ts"],
            "event": "subagent-stop-ignored",
            "child_session_id": "agy-child",
            "fully_idle": False,
        }
    ]
    assert _lifecycle_events(adapter, "subagent-marker-unjudged") == []
    assert _lifecycle_events(adapter, "subagent-marker-unreadable") == []


def test_wait_for_completion_without_a_spawn_marker_is_unchanged(tmp_path):
    """Gating: a profile without the key reads the child's final Stop as the
    turn end, exactly as before — the rule must not leak to other CLIs."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    adapter.profile = dataclasses.replace(adapter.profile, subagent_spawn_marker=None)
    _, child_t = _agy_child_run(tmp_path, adapter, impl)

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-child"
    assert result.transcript_path == child_t
    assert adapter.watcher.calls == 3
    assert _lifecycle_events(adapter, "subagent-stop-ignored") == []


def test_an_unjudged_stop_is_admitted_and_crumbed_once(tmp_path):
    """A Stop the rule cannot judge (no folder named by its id) is admitted as
    before, never silently read as own: the crumb fires once per attempt."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [_agy_stop("agy-parent", "/yield.jsonl", False), _agy_stop("agy-parent", None, True)]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert adapter.watcher.calls == 2
    (crumb,) = _lifecycle_events(adapter, "subagent-marker-unjudged")
    assert crumb["session_id"] == "agy-parent"
    assert crumb["transcript_path"] == "/yield.jsonl"


def test_an_unreadable_marker_store_admits_the_stop_and_crumbs_once(tmp_path, monkeypatch):
    """A store read fault admits the Stop as before (failing toward acceptance)
    and is journaled once with the error — never folded into "not a child"."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    _, child_t = _agy_child_run(tmp_path, adapter, impl)
    real_scandir = os.scandir

    def denied(path):
        if Path(path).name == "brain":
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(generic.os, "scandir", denied)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-child"  # admitted: the fault judged nothing
    assert result.transcript_path == child_t
    (crumb,) = _lifecycle_events(adapter, "subagent-marker-unreadable")
    assert crumb["session_id"] == "agy-parent"
    assert crumb["error"].startswith("PermissionError")
    assert _lifecycle_events(adapter, "subagent-stop-ignored") == []


def test_wait_for_completion_ignores_foreign_identified_lifecycle_events(tmp_path):
    """A nested CLI inherits the relay environment and writes into the parent's
    stream (#767). Its announced SessionStart marks its id foreign, so neither
    its Stop nor its SessionEnd may re-point the identity or end the session:
    only the parent's own Stop completes it."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    outer_id = "outer-session"
    child_id = "nested-child"
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=outer_id, transcript_path="/outer.jsonl"),
            _hook_event("SessionStart", session_id=child_id, transcript_path="/child.jsonl"),
            _stop_event("3-1-dev-1", child_id, "/child.jsonl"),
            _hook_event("SessionEnd", session_id=child_id, transcript_path="/child.jsonl"),
            _stop_event("3-1-dev-1", outer_id, "/outer.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == outer_id
    assert result.transcript_path == "/outer.jsonl"
    assert result.stop_seen is True
    ignored = [
        entry
        for entry in _lifecycle_lines(adapter)
        if entry["event"] == "foreign-hook-event-ignored"
    ]
    # one crumb per foreign id, on its first dropped event (the announcing start)
    (crumb,) = ignored
    assert crumb == {
        "ts": crumb["ts"],
        "event": "foreign-hook-event-ignored",
        "hook_event": "SessionStart",
        "foreign_session_id": child_id,
        "dropped_so_far": 1,
    }
    assert "/child.jsonl" not in json.dumps(ignored)


def test_wait_for_completion_accepts_identified_session_end_before_any_start(tmp_path):
    """An identified SessionEnd that arrives before any SessionStart never
    announced a foreign id, so it is the launched session's own exit — a CLI
    that quit before its SessionStart hook fired (the #727 trust-dialog exit,
    see test_no_work_session_end_after_nudge_echo). It must crash the session,
    not be dropped (dropping it hung the loop forever: review blocker B2)."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [_hook_event("SessionEnd", session_id="outer-session", transcript_path="/outer.jsonl")]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert result.session_id == "outer-session"
    assert not any(
        entry["event"] == "foreign-hook-event-ignored" for entry in _lifecycle_lines(adapter)
    )


def test_wait_for_completion_ignores_child_end_after_unidentified_session_start(tmp_path):
    """An anonymous first SessionStart (a payload the relay could not read)
    still uses up the launched session's slot, so a nested child's identified
    start after it is foreign: the child's Stop and SessionEnd are dropped and
    the parent's own identified Stop completes the session."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    outer_id = "outer-session"
    child_id = "nested-child"
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=None),
            _hook_event("SessionStart", session_id=child_id, transcript_path="/child.jsonl"),
            _stop_event("3-1-dev-1", child_id, "/child.jsonl"),
            _hook_event("SessionEnd", session_id=child_id, transcript_path="/child.jsonl"),
            _stop_event("3-1-dev-1", outer_id, "/outer.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == outer_id
    assert result.transcript_path == "/outer.jsonl"
    ignored = [
        entry
        for entry in _lifecycle_lines(adapter)
        if entry["event"] == "foreign-hook-event-ignored"
    ]
    assert [(entry["hook_event"], entry["foreign_session_id"]) for entry in ignored] == [
        ("SessionStart", child_id)
    ]


def _unannounced_child_end_run(tmp_path, monkeypatch, pinned_session_id):
    """DW-508's stream: the parent starts, a nested child that never announced a
    SessionStart fires SessionEnd, then the parent's own Stop. The done spec
    lands with the parent's Stop (call 3), so a session the child's end crashed
    at call 2 finds no artifact to grade."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    parent_id = pinned_session_id or "outer-session"

    def flush_terminal_spec(call_n):
        if call_n == 3:
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=parent_id, transcript_path="/outer.jsonl"),
            _hook_event("SessionEnd", session_id="nested-child", transcript_path="/child.jsonl"),
            _stop_event("3-1-dev-1", parent_id, "/outer.jsonl"),
        ],
        on_call=flush_terminal_spec,
    )
    handle = SessionHandle(task_id="3-1-dev-1", native_id="@1", pinned_session_id=pinned_session_id)
    return adapter, adapter.wait_for_completion(handle, _dev_spec(tmp_path))


def test_wait_for_completion_pinned_drops_an_unannounced_child_session_end(tmp_path, monkeypatch):
    """DW-505/508: with the launch-time id pinned on the handle, a nested child's
    SessionEnd is foreign even though the child never announced a SessionStart,
    so it neither crashes the parent nor re-points its identity.

    Ablation guard: delete the pinned-only SessionEnd branch in
    `SessionAttribution.admit` and this crashes like the unpinned twin below."""
    pinned = str(uuid.uuid4())
    adapter, result = _unannounced_child_end_run(tmp_path, monkeypatch, pinned)

    assert result.status == "completed"
    assert result.session_id == pinned
    assert result.transcript_path == "/outer.jsonl"
    ignored = [
        entry
        for entry in _lifecycle_lines(adapter)
        if entry["event"] == "foreign-hook-event-ignored"
    ]
    assert [(entry["hook_event"], entry["foreign_session_id"]) for entry in ignored] == [
        ("SessionEnd", "nested-child")
    ]


class _LaunchingUnitMux(_UnitMux):
    """`_UnitMux` plus the launch ops `start_session` performs (the session
    already exists, so no `new_session`); records the window command."""

    def __init__(self):
        super().__init__()
        self.command = ""

    def new_window(self, session, name, cwd, env, command):
        self.command = command
        return "@1"

    def pipe_pane(self, window_id, log_file):
        return None


def test_pinned_id_from_start_session_drives_wait_for_completion(tmp_path, monkeypatch):
    """DW-505/508 through ONE handle: the claude profile's `start_session` mints the
    id, launches it as `--session-id <id>`, and `wait_for_completion` on the
    RETURNED handle pins attribution to it — so an unannounced child SessionEnd is
    dropped and crumbed while the parent's Stop completes the session."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _LaunchingUnitMux()
    adapter, impl = make_dev_adapter(tmp_path, mux=mux)
    spec = _dev_spec(tmp_path)

    handle = adapter.start_session(spec)
    pinned = handle.pinned_session_id
    assert pinned is not None
    assert shlex.split(mux.command)[-2:] == ["--session-id", pinned]

    def flush_terminal_spec(call_n):
        if call_n == 3:
            spec_path = impl / "spec-3-1-foo.md"
            spec_path.write_text("---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n")
            # The handle's launched_ns is real (time.time_ns() at start_session),
            # and a Windows mtime comes from a coarser clock, so a spec written
            # just after can read as older than the launch and be skipped as a
            # stale prior artifact. Stamp it past the launch.
            later = handle.launched_ns + _MTIME_TICK_NS
            os.utime(spec_path, ns=(later, later))

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=pinned, transcript_path="/outer.jsonl"),
            _hook_event("SessionEnd", session_id="nested-child", transcript_path="/child.jsonl"),
            _stop_event(spec.task_id, pinned, "/outer.jsonl"),
        ],
        on_call=flush_terminal_spec,
    )
    result = adapter.wait_for_completion(handle, spec)

    assert result.status == "completed"
    assert result.session_id == pinned
    ignored = [
        entry
        for entry in _lifecycle_lines(adapter)
        if entry["event"] == "foreign-hook-event-ignored"
    ]
    assert [(entry["hook_event"], entry["foreign_session_id"]) for entry in ignored] == [
        ("SessionEnd", "nested-child")
    ]


def test_wait_for_completion_unpinned_admits_an_unannounced_child_session_end(
    tmp_path, monkeypatch
):
    """The same stream without a pin: the accepted limitation stands, so the
    child's SessionEnd reads as the parent's own and crashes the session. Proves
    the pin — not some other filter — is what drops it in the test above."""
    adapter, result = _unannounced_child_end_run(tmp_path, monkeypatch, None)

    assert result.status == "crashed"
    assert not any(
        entry["event"] == "foreign-hook-event-ignored" for entry in _lifecycle_lines(adapter)
    )


def test_wait_for_completion_foreign_start_never_repoints_transcript(tmp_path, monkeypatch):
    """Review finding M2: a nested child's SessionStart as the LAST hook event,
    then window death. The dropped start must not re-point the identity or the
    transcript at the child's, so the crash is reported against the parent's
    session and transcript (the ones the engine reads usage and evidence from).

    Ablation: turn the non-admitted `continue` into crumb-and-fall-through and
    this fails (the PR's own foreign-start test passed under that change)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False  # dies after the child's start
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="sess-a", transcript_path="/a.jsonl"),
            _hook_event("SessionStart", session_id="sess-b", transcript_path="/b.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert result.session_id == "sess-a"
    assert result.transcript_path == "/a.jsonl"


def test_wait_for_completion_crumbs_each_foreign_id_once(tmp_path):
    """Two nested children, each with several dropped events: one
    `foreign-hook-event-ignored` crumb per foreign id (on its announcing
    start), each carrying the running drop count — not one crumb per event.

    Ablation: crumb every dropped event and the single-crumb-per-id assertion
    fails."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="parent", transcript_path="/p.jsonl"),
            _hook_event("SessionStart", session_id="child-1", transcript_path="/c1.jsonl"),
            _stop_event("3-1-dev-1", "child-1", "/c1.jsonl"),
            _hook_event("SessionStart", session_id="child-2", transcript_path="/c2.jsonl"),
            _stop_event("3-1-dev-1", "child-2", "/c2.jsonl"),
            _stop_event("3-1-dev-1", "child-1", "/c1.jsonl"),
            _hook_event("SessionEnd", session_id="child-2", transcript_path="/c2.jsonl"),
            _stop_event("3-1-dev-1", "parent", "/p.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "parent"
    ignored = [
        (entry["foreign_session_id"], entry["hook_event"], entry["dropped_so_far"])
        for entry in _lifecycle_lines(adapter)
        if entry["event"] == "foreign-hook-event-ignored"
    ]
    assert ignored == [("child-1", "SessionStart", 1), ("child-2", "SessionStart", 3)]


def test_foreign_hook_events_count_reaches_heartbeat_and_timeout_fired(tmp_path, monkeypatch):
    """A session whose only hook events were a nested child's times out with
    the drop count visible where an operator looks: heartbeat.json's
    `foreign_hook_events` and the `timeout-fired` crumb (#767). A timeout
    caused by dropped events is then diagnosable from the journal alone.

    Ablation: drop the key from either payload and this fails."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)

    def advance(call_n):
        # the third event's tick crosses a heartbeat interval; the idle tick
        # after it crosses the deadline
        if call_n == 3:
            clock["mono"] += generic.HEARTBEAT_INTERVAL_S + 1.0
        elif call_n > 3:
            clock["mono"] += 1000.0

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="parent", transcript_path=None),
            _hook_event("SessionStart", session_id="child", transcript_path=None),
            _stop_event("3-1-dev-1", "child", None),
        ],
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))

    assert result.status == "timeout"
    assert [hb["foreign_hook_events"] for hb in heartbeats] == [0, 2]
    (fired,) = _lifecycle_events(adapter, "timeout-fired")
    assert fired["foreign_hook_events"] == 2


def test_wait_for_completion_accepts_rotated_session_id_stop(tmp_path):
    """A session id can rotate without a new SessionStart (claude /clear or
    compaction). The rotated id never announced itself, so its Stop is the
    launched session's own turn-end and completes it (review finding M1: the
    allow-list dropped it and the session stalled)."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="sess-a", transcript_path="/a.jsonl"),
            _stop_event("3-1-dev-1", "sess-b", "/b.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "sess-b"
    assert result.transcript_path == "/b.jsonl"
    assert not any(
        entry["event"] == "foreign-hook-event-ignored" for entry in _lifecycle_lines(adapter)
    )


def test_wait_for_completion_rebinds_on_clear_source_start(tmp_path):
    """A /clear fires a fresh SessionStart with a new id and source "clear". That
    is the launched session rotating its id, not a nested CLI, so attribution
    rebinds to it: its Stop completes the session under the new id and nothing
    is journaled as foreign (#767)."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="sess-a", transcript_path="/a.jsonl"),
            _hook_event(
                "SessionStart", session_id="sess-b", transcript_path="/b.jsonl", source="clear"
            ),
            _stop_event("3-1-dev-1", "sess-b", "/b.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "sess-b"
    assert result.transcript_path == "/b.jsonl"
    assert not any(
        entry["event"] == "foreign-hook-event-ignored" for entry in _lifecycle_lines(adapter)
    )


def test_wait_for_completion_copilot_bound_subagent_stop_not_crumbed(tmp_path):
    """Once Copilot's sessionStart binds the main id, a subagent's toolu_ Stop
    still passes attribution (the toolu_ id never announced a start) and is
    dropped by the subagent_stop_without_transcript filter instead — so it is
    never journaled as a foreign session, and the main Stop completes."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="copilot")

    def flush_terminal_spec(call_n):
        # the spec lands only after the (ignored) subagent Stop, as in
        # test_wait_for_completion_skips_transcriptless_subagent_stop
        if call_n == 3:
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="main-sess", transcript_path=None),
            _stop_event("3-1-dev-1", "toolu_bdrk_subagent", None),  # subagent: ignored
            _stop_event("3-1-dev-1", "main-sess", "/run/events.jsonl"),  # main turn-end
        ],
        on_call=flush_terminal_spec,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "main-sess"
    assert result.transcript_path == "/run/events.jsonl"
    assert not any(
        entry["event"] == "foreign-hook-event-ignored" for entry in _lifecycle_lines(adapter)
    )


def test_wait_for_completion_keeps_identified_stop_for_stop_only_profile(tmp_path):
    """A Stop-only profile (no SessionStart) never binds, so attribution admits
    every event and its established identified-Stop completion stays intact. The
    transcript sits under no folder named by the id, so the spawn-marker rule
    (DW-548) cannot judge it: admitted, with that one crumb."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "stop-only-session", "/legacy.jsonl")]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "stop-only-session"
    assert result.transcript_path == "/legacy.jsonl"
    assert [e["event"] for e in _lifecycle_lines(adapter)] == ["subagent-marker-unjudged"]


CODEX_SESSION = "019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5b"


def _codex_home(tmp_path, monkeypatch):
    """A CODEX_HOME under tmp_path (HOME/USERPROFILE too, so a resolver that
    ignored CODEX_HOME cannot find the operator's real ~/.codex)."""
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return home


def _write_codex_rollout(home, session_id=CODEX_SESSION, input_tokens=500, output_tokens=60):
    folder = home / "sessions" / "2026" / "10" / "12"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-10-12T00-30-00-{session_id}.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": session_id}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": input_tokens,
                        "cached_input_tokens": 0,
                        "output_tokens": output_tokens,
                    }
                },
            },
        },
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def _codex_dev_adapter(tmp_path, profile_name="codex"):
    adapter, impl = make_dev_adapter(tmp_path, profile_name=profile_name)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n", encoding="utf-8"
    )
    return adapter


def test_codex_stop_without_transcript_resolves_rollout(tmp_path, monkeypatch):
    """#775's symptom: codex hooks that arrive with no transcript_path (a Windows
    relay decoding stdin with cp1252) left the session untracked. The rollout is
    found by session id instead, rides the SessionResult, and tallies.

    Ablation: delete the intake `try_resolve()` call and this fails — the result
    carries no transcript, and read_usage is None."""
    rollout = _write_codex_rollout(_codex_home(tmp_path, monkeypatch))
    adapter = _codex_dev_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=CODEX_SESSION),
            _stop_event("3-1-dev-1", CODEX_SESSION, None),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert Path(result.transcript_path) == rollout
    assert adapter.read_usage(result) == TokenUsage(input_tokens=500, output_tokens=60)
    (resolved,) = _lifecycle_events(adapter, "transcript-resolved")
    assert resolved["session_id"] == CODEX_SESSION
    assert resolved["hook_transcript_path"] is None
    assert Path(resolved["path"]) == rollout
    assert _lifecycle_events(adapter, "transcript-unresolved") == []


def test_codex_garbled_hook_path_is_replaced_and_sticks(tmp_path, monkeypatch):
    """A garbled (code-page-mangled) hook path names no file. It is replaced by
    the rollout resolved at SessionStart, and the Stop that repeats the SAME
    garbled path must not overwrite the resolution.

    Ablation: delete the stickiness guard (`hook_path = None` for an unusable
    path once resolved) and this fails — the result carries the garbled path."""
    rollout = _write_codex_rollout(_codex_home(tmp_path, monkeypatch))
    garbled = str(tmp_path / "Ã\x81nna" / "rollout.jsonl")
    adapter = _codex_dev_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=CODEX_SESSION, transcript_path=garbled),
            _stop_event("3-1-dev-1", CODEX_SESSION, garbled),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert Path(result.transcript_path) == rollout
    (resolved,) = _lifecycle_events(adapter, "transcript-resolved")
    assert resolved["hook_transcript_path"] == garbled


def test_codex_existing_hook_path_wins(tmp_path, monkeypatch):
    """A hook path that names a real file is used as-is: the by-id lookup never
    runs, so the healthy path (every Linux codex session) costs no glob."""
    rollout = _write_codex_rollout(_codex_home(tmp_path, monkeypatch))

    def boom(*_a, **_k):
        raise AssertionError("resolve_transcript must not run for a readable hook path")

    monkeypatch.setattr(generic.tokens, "resolve_transcript", boom)
    adapter = _codex_dev_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=CODEX_SESSION, transcript_path=str(rollout)),
            _stop_event("3-1-dev-1", CODEX_SESSION, str(rollout)),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.transcript_path == str(rollout)
    assert _lifecycle_events(adapter, "transcript-resolved") == []
    assert _lifecycle_events(adapter, "transcript-unresolved") == []


def test_codex_unresolved_stop_is_crumbed_without_session_id(tmp_path, monkeypatch):
    """Both payloads collapsed to `{}`: no session id, no path. Nothing can be
    resolved, and that must be visible rather than an untracked session with no
    record of why.

    Ablation: gate the `transcript-unresolved` crumb on `session_id` and this
    fails."""
    _write_codex_rollout(_codex_home(tmp_path, monkeypatch))
    adapter = _codex_dev_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=None),
            _stop_event("3-1-dev-1", None, None),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.transcript_path is None
    (unresolved,) = _lifecycle_events(adapter, "transcript-unresolved")
    assert unresolved["session_id"] is None
    assert unresolved["hook_transcript_path"] is None


def test_codex_window_death_resolves_at_exit(tmp_path, monkeypatch):
    """SessionStart fired before the rollout existed and the window died before
    any Stop: the window-death exit still resolves, so the crashed result
    carries the rollout for usage and salvage.

    Ablation: remove the `try_resolve()` call in the dead-window branch and this
    fails."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    home = _codex_home(tmp_path, monkeypatch)
    adapter, _ = make_dev_adapter(tmp_path, profile_name="codex")
    adapter._window_alive = lambda handle: False
    created: list[Path] = []

    def create_rollout(call_n):
        if call_n == 2:
            created.append(_write_codex_rollout(home))

    adapter.watcher = _ScriptedWatcher(
        [_hook_event("SessionStart", session_id=CODEX_SESSION)], on_call=create_rollout
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert created
    assert Path(result.transcript_path) == created[0]
    assert len(_lifecycle_events(adapter, "transcript-resolved")) == 1


def test_codex_stall_reprobe_death_resolves_at_exit(tmp_path, monkeypatch):
    """The other window-death exit: alive at the top-of-tick probe, dead at
    the stall-expiry re-probe. A rollout that appeared after SessionStart
    still rides the crashed result.

    Ablation: remove the `try_resolve()` call before the stall re-probe's
    crash return and this fails."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    home = _codex_home(tmp_path, monkeypatch)
    adapter, _ = make_dev_adapter(tmp_path, profile_name="codex")
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    alive_calls = {"n": 0}

    def flaky_alive(handle):
        alive_calls["n"] += 1
        return alive_calls["n"] == 1

    adapter._window_alive = flaky_alive
    # heartbeat-free clock: the heartbeat's own resolve must not be what finds it
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    monkeypatch.setattr(generic, "HEARTBEAT_INTERVAL_S", 1e9)
    created: list[Path] = []

    def expire_after_rollout(call_n):
        if call_n == 3:
            created.append(_write_codex_rollout(home))
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=CODEX_SESSION),
            _stop_event("3-1-dev-1", CODEX_SESSION, None),
        ],
        on_call=expire_after_rollout,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert alive_calls["n"] == 2
    assert created
    assert Path(result.transcript_path) == created[0]
    assert len(_lifecycle_events(adapter, "transcript-resolved")) == 1


@pytest.mark.parametrize("exit_kind", ["timeout", "abort-top", "abort-after-wait"])
def test_codex_non_hook_exits_resolve(tmp_path, monkeypatch, exit_kind):
    """SessionStart came before its rollout existed, and the session then ends
    on an exit no hook event precedes (timeout, or a hard stop at either poll)
    before the next heartbeat: the exit itself resolves, so the result carries
    the rollout.

    Ablation: remove the `try_resolve()` call ahead of that exit's return and
    the matching case fails."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    home = _codex_home(tmp_path, monkeypatch)
    adapter, _ = make_dev_adapter(tmp_path, profile_name="codex")
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    # heartbeat-free after the first tick: its own resolve must not find it
    monkeypatch.setattr(generic, "HEARTBEAT_INTERVAL_S", 1e9)
    created: list[Path] = []

    def alive(handle):
        # past the post-wait poll, so the top-of-loop poll is the one to fire
        if exit_kind == "abort-top" and created:
            _lodge_stop_request(adapter, "hard")
        return True

    adapter._window_alive = alive

    def create_then_exit(call_n):
        if call_n != 2:
            return
        created.append(_write_codex_rollout(home))
        if exit_kind == "timeout":
            clock["t"] += 1000.0
        elif exit_kind == "abort-after-wait":
            _lodge_stop_request(adapter, "hard")

    adapter.watcher = _ScriptedWatcher(
        [_hook_event("SessionStart", session_id=CODEX_SESSION)], on_call=create_then_exit
    )

    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))

    assert result.status == ("timeout" if exit_kind == "timeout" else "aborted")
    assert adapter.watcher.calls == 2
    assert created
    assert Path(result.transcript_path) == created[0]
    assert len(_lifecycle_events(adapter, "transcript-resolved")) == 1


def test_codex_live_stall_resolves_at_exit(tmp_path, monkeypatch):
    """The stall exit under a live window: a rollout that appeared after
    SessionStart, with no hook event since, still rides the stalled result.

    Ablation: move the stall exit's `try_resolve()` back inside the dead-window
    branch and this fails."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    home = _codex_home(tmp_path, monkeypatch)
    adapter, _ = make_dev_adapter(tmp_path, profile_name="codex")
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    monkeypatch.setattr(generic, "HEARTBEAT_INTERVAL_S", 1e9)
    created: list[Path] = []

    def expire_after_rollout(call_n):
        if call_n == 3:
            created.append(_write_codex_rollout(home))
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=CODEX_SESSION),
            _stop_event("3-1-dev-1", CODEX_SESSION, None),
        ],
        on_call=expire_after_rollout,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "stalled"
    assert created
    assert Path(result.transcript_path) == created[0]
    assert len(_lifecycle_events(adapter, "transcript-resolved")) == 1


def test_non_codex_stop_without_transcript_never_resolves(tmp_path, monkeypatch):
    """Scope pin: only codex-rollout transcripts are resolvable by id. A claude
    Stop with no path stays untracked and crumbs nothing new, even with a codex
    rollout of the same id on disk."""
    _write_codex_rollout(_codex_home(tmp_path, monkeypatch))

    def boom(*_a, **_k):
        raise AssertionError("resolve_transcript must not run for a non-codex profile")

    monkeypatch.setattr(generic.tokens, "resolve_transcript", boom)
    adapter = _codex_dev_adapter(tmp_path, profile_name="claude")
    adapter.watcher = _ScriptedWatcher([_stop_event("3-1-dev-1", CODEX_SESSION, None)])

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.transcript_path is None
    assert adapter.read_usage(result) is None
    events = {entry["event"] for entry in _lifecycle_lines(adapter)}
    assert not events & {"transcript-resolved", "transcript-unresolved"}


def test_payload_error_is_crumbed_and_stop_still_completes(tmp_path):
    """A Stop whose payload the relay could not read still completes exactly as
    before — completion rides on the event, not the payload — and the degrade is
    crumbed with the relay's tag.

    Ablation: remove the `hook-payload-unreadable` crumb and this fails."""
    adapter = _codex_dev_adapter(tmp_path, profile_name="claude")
    stop = dataclasses.replace(
        _stop_event("3-1-dev-1", None, None), payload_error="JSONDecodeError"
    )
    adapter.watcher = _ScriptedWatcher([stop])

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.stop_seen is True
    (crumb,) = _lifecycle_events(adapter, "hook-payload-unreadable")
    assert crumb["hook_event"] == "Stop"
    assert crumb["payload_error"] == "JSONDecodeError"


def test_wait_for_completion_keeps_matching_parent_session_end_crash(tmp_path):
    """The launched session's own SessionEnd (same id as its bound start) is
    admitted and still crashes the session."""
    adapter, _ = make_dev_adapter(tmp_path)
    outer_id = "outer-session"
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=outer_id, transcript_path="/outer.jsonl"),
            _hook_event("SessionEnd", session_id=outer_id, transcript_path="/outer.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert result.session_id == outer_id
    assert result.transcript_path == "/outer.jsonl"
    # An untagged (pre-DW-507) start leaves lineage unavailable: that crumb, no other.
    assert [entry["event"] for entry in _lifecycle_lines(adapter)] == ["hook-lineage-untrusted"]


def test_wait_for_completion_preserves_no_id_hook_compatibility(tmp_path):
    """Id-less events carry no attribution signal and are always admitted, so a
    relay/CLI that sends no session id completes exactly as before."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id=None, transcript_path="/legacy.jsonl"),
            _stop_event("3-1-dev-1", None, "/legacy.jsonl"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id is None
    assert result.transcript_path == "/legacy.jsonl"
    # An untagged (pre-DW-507) start leaves lineage unavailable: that crumb, no other.
    assert [entry["event"] for entry in _lifecycle_lines(adapter)] == ["hook-lineage-untrusted"]


def test_trusted_lineage_drops_a_nested_childs_clear_rotation_and_stop(tmp_path):
    """DW-507: once the launched session's first SessionStart is tagged
    `lineage: "match"`, a `mismatch`-tagged event is foreign. The case the #767
    rules alone cannot catch: a nested child rotating its id with a `clear`
    start and no preceding SessionEnd would rebind, and its Stop would then
    complete the session under the child's identity. Here both are dropped and
    the parent's own Stop completes it.

    Ablation: delete the trusted-mismatch check at the top of
    `SessionAttribution.admit` and this fails — the session completes on the
    child's Stop with the child's id and transcript."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event(
                "SessionStart", session_id="outer", transcript_path="/outer.jsonl", lineage="match"
            ),
            _hook_event(
                "SessionStart",
                session_id="child-new",
                transcript_path="/child.jsonl",
                source="clear",
                lineage="mismatch",
            ),
            _stop_event("3-1-dev-1", "child-new", "/child.jsonl", lineage="mismatch"),
            _stop_event("3-1-dev-1", "outer", "/outer.jsonl", lineage="match"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "outer"
    assert result.transcript_path == "/outer.jsonl"
    lines = _lifecycle_lines(adapter)
    assert [entry["event"] for entry in lines] == ["foreign-hook-event-ignored"]
    assert lines[0] == {
        "ts": lines[0]["ts"],
        "event": "foreign-hook-event-ignored",
        "hook_event": "SessionStart",
        "foreign_session_id": "child-new",
        "dropped_so_far": 1,
    }


def test_trusted_lineage_drops_id_less_mismatch_stops_and_crumbs_them_once(tmp_path):
    """DW-507: id-less events used to always pass attribution. Under a trusted
    lineage an id-less `mismatch` Stop is a nested child's and is dropped; the
    drops share one crumb (`foreign_session_id: null`, the #767 shape), an
    empty-string id included.

    Ablation: key the dedup on the raw `session_id` and a second crumb with
    `foreign_session_id: ""` appears; delete the trusted-mismatch check in `SessionAttribution.admit`
    and this fails — the first id-less Stop completes the session with the
    child's transcript."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event(
                "SessionStart", session_id="outer", transcript_path="/outer.jsonl", lineage="match"
            ),
            _stop_event("3-1-dev-1", None, "/child.jsonl", lineage="mismatch"),
            # An empty-string id is id-less too: it shares the None-keyed crumb.
            _stop_event("3-1-dev-1", "", "/child.jsonl", lineage="mismatch"),
            _stop_event("3-1-dev-1", "outer", "/outer.jsonl", lineage="match"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "outer"
    assert result.transcript_path == "/outer.jsonl"
    (crumb,) = _lifecycle_lines(adapter)
    assert crumb == {
        "ts": crumb["ts"],
        "event": "foreign-hook-event-ignored",
        "hook_event": "Stop",
        "foreign_session_id": None,
        "dropped_so_far": 1,
    }


def test_trusted_lineage_mismatch_stop_is_counted_not_completed(tmp_path, monkeypatch):
    """DW-507 acceptance: a nested child's `mismatch` Stop after a `match` first
    start never completes the session, and it is counted in
    `foreign_hook_events` where an operator looks (timeout-fired, heartbeat)."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0

    def advance(call_n):
        if call_n > 2:
            clock["mono"] += 1000.0

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("SessionStart", session_id="parent", lineage="match"),
            _stop_event("3-1-dev-1", "child", None, lineage="mismatch"),
        ],
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))

    assert result.status == "timeout"
    assert result.stop_seen is False
    (fired,) = _lifecycle_events(adapter, "timeout-fired")
    assert fired["foreign_hook_events"] == 1


def _pinned_timeout_run(tmp_path, monkeypatch, make_events):
    """Drive a pinned handle through `make_events(pinned_id)` to its timeout:
    nothing in these streams completes the session, so once the script runs dry
    the clock crosses the deadline and ends the wait."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0
    pinned = str(uuid.uuid4())
    events = make_events(pinned)
    n_events = len(events)

    def advance(call_n):
        if call_n > n_events:
            clock["mono"] += 1000.0

    adapter.watcher = _ScriptedWatcher(events, on_call=advance)
    handle = SessionHandle(task_id="3-1-dev-1", native_id="@1", pinned_session_id=pinned)
    result = adapter.wait_for_completion(handle, _short_spec(tmp_path, timeout_s=100.0))
    assert result.status == "timeout"
    return adapter, result, pinned


def test_pinned_session_id_mismatch_is_crumbed_once(tmp_path, monkeypatch):
    """DW-509: a CLI that reports an id other than the launch-time pin on its
    first non-rebind SessionStart (here an overlay's `--resume`) is foreign to
    attribution, so its own Stop is dropped and only the timeout ends it. The
    divergence is visible as ONE `pinned-session-id-mismatch` crumb; a later
    child's `startup` start does not crumb again.

    Ablation: delete the crumb in `wait_for_completion` and this fails; drop the
    `pin_checked` latch and the child's start crumbs a second time."""
    adapter, result, pinned = _pinned_timeout_run(
        tmp_path,
        monkeypatch,
        lambda pinned: [
            _hook_event("SessionStart", session_id="resumed-id", source="resume"),
            _stop_event("3-1-dev-1", "resumed-id", None),
            _hook_event("SessionStart", session_id="child-id", source="startup"),
        ],
    )

    assert result.stop_seen is False
    (crumb,) = _lifecycle_events(adapter, "pinned-session-id-mismatch")
    assert crumb == {
        "ts": crumb["ts"],
        "event": "pinned-session-id-mismatch",
        "pinned_session_id": pinned,
        "reported_session_id": "resumed-id",
        "source": "resume",
    }


def test_pinned_session_id_match_settles_the_check(tmp_path, monkeypatch):
    """DW-509 negative: a first start carrying the pin settles the check, so a
    nested child's `startup` start after it is attribution's business (dropped
    and crumbed as foreign), not a pin mismatch.

    Ablation: drop the `pin_checked` latch and the child's start crumbs."""
    adapter, _, _ = _pinned_timeout_run(
        tmp_path,
        monkeypatch,
        lambda pinned: [
            _hook_event("SessionStart", session_id=pinned, source="startup"),
            _hook_event("SessionStart", session_id="child-id", source="startup"),
        ],
    )

    assert _lifecycle_events(adapter, "pinned-session-id-mismatch") == []
    ignored = _lifecycle_events(adapter, "foreign-hook-event-ignored")
    assert [(entry["hook_event"], entry["foreign_session_id"]) for entry in ignored] == [
        ("SessionStart", "child-id")
    ]


@pytest.mark.parametrize(
    ("parent_id", "expected"),
    [(None, []), ("resumed-id", [("resumed-id", "resume")])],
    ids=["parent-honours-pin", "parent-ignores-pin"],
)
def test_pinned_session_id_check_defers_a_nested_mismatch_start(
    tmp_path, monkeypatch, parent_id, expected
):
    """DW-509: a nested CLI's start (one launched by a parallel SessionStart
    hook) can reach the events dir before the launched session's own. Rejected
    by the pin and tagged `mismatch` by the relay, it is not the CLI's answer to
    `--session-id`, so the check waits for the next start: a parent carrying
    the pin crumbs nothing, and a parent reporting another id is the one named.

    Ablation: drop the `admitted or lineage != "mismatch"` guard and the child's
    start crumbs in both cases (and latches the check before the parent's)."""
    adapter, _, _ = _pinned_timeout_run(
        tmp_path,
        monkeypatch,
        lambda pinned: [
            _hook_event(
                "SessionStart", session_id="child-id", source="startup", lineage="mismatch"
            ),
            _hook_event(
                "SessionStart",
                session_id=parent_id or pinned,
                source="resume" if parent_id else "startup",
                lineage="match",
            ),
        ],
    )

    crumbs = _lifecycle_events(adapter, "pinned-session-id-mismatch")
    assert [(c["reported_session_id"], c["source"]) for c in crumbs] == expected


def test_pinned_session_id_check_skips_anonymous_and_rebind_starts(tmp_path, monkeypatch):
    """DW-509 negative: an anonymous start (unreadable payload) carries no id to
    compare, and a `compact` rotation is the launched session changing its own
    id, so neither is a pin mismatch.

    Ablation: drop the `source not in REBIND_SOURCES` guard and the rotation
    crumbs."""
    adapter, _, _ = _pinned_timeout_run(
        tmp_path,
        monkeypatch,
        lambda pinned: [
            _hook_event("SessionStart", session_id=None),
            _hook_event("SessionStart", session_id="rotated-id", source="compact"),
        ],
    )

    assert _lifecycle_events(adapter, "pinned-session-id-mismatch") == []


@pytest.mark.parametrize(
    ("first_tag", "reason"),
    [("mismatch", "miscalibrated"), ("unknown", "unavailable"), (None, "unavailable")],
)
def test_untrusted_lineage_crumbs_once_and_keeps_the_767_rules(tmp_path, first_tag, reason):
    """DW-507: a first SessionStart not tagged `match` leaves lineage untrusted
    for the attempt — a `mismatch` Stop is admitted exactly as before — and the
    degrade is visible as ONE `hook-lineage-untrusted` crumb carrying the reason
    and the first start's tag, however many starts follow.

    Ablation: delete the crumb in `wait_for_completion` and this fails; drop the
    `lineage_crumbed` latch and the second start crumbs again."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event(
                "SessionStart",
                session_id="outer",
                transcript_path="/outer.jsonl",
                lineage=first_tag,
            ),
            _hook_event(
                "SessionStart",
                session_id="outer",
                transcript_path="/outer.jsonl",
                source="compact",
                lineage=first_tag,
            ),
            _stop_event("3-1-dev-1", "outer", "/outer.jsonl", lineage="mismatch"),
        ]
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "outer"
    (crumb,) = _lifecycle_lines(adapter)
    assert crumb == {
        "ts": crumb["ts"],
        "event": "hook-lineage-untrusted",
        "reason": reason,
        "lineage": first_tag,
    }


def test_wait_for_completion_transcriptless_stop_is_terminal_without_flag(tmp_path, monkeypatch):
    """Gating: a profile without subagent_stop_without_transcript (claude) still
    treats every Stop as the main turn-end, so a result-less one stalls the dev
    stage (0 nudges) — the filter must not leak to other CLIs.

    The result-less Stop waits out the dev read-back's full ``RESULT_GRACE_S``
    before the stall verdict; it runs on the adapter-scoped fake clock with each
    poll's sleep as the event that advances it, so the production grace and its
    deadline order are kept without 15 s of real waiting. The final clock
    reading proves the whole grace elapsed rather than being skipped."""
    adapter, _ = make_dev_adapter(tmp_path, profile_name="claude")
    adapter._stall_grace_s = 0  # isolate the gating from the idle-grace path
    assert adapter.profile.subagent_stop_without_transcript is False
    clock = _frozen_stall_clock(monkeypatch, sleep_advances=True)
    adapter.watcher = _ScriptedWatcher([_stop_event("3-1-dev-1", "sess", None)])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert clock["t"] == 1000.0 + generic.RESULT_GRACE_S


def test_dev_stall_grace_defaults_from_policy(tmp_path):
    # dev sessions tolerate a result-less Stop (a turn ended awaiting a background
    # process) for the policy grace; the base/non-dev adapter never does (grace 0).
    dev, _ = make_dev_adapter(tmp_path)
    assert dev._stall_grace_s == float(LimitsPolicy().dev_stall_grace_s)
    base = GenericTmuxAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy(dev_stall_grace_s=600)),
        profile=get_profile("claude"),
    )
    assert base._stall_grace_s == 0.0


# -------------------- launch-stall + dead-window nudge parity (#470/#504)
#
# Two-way contract-parity link: tests/test_opencode_http.py carries identically
# named tests under its matching header (phase 2 adds that reciprocal link).
# Changes to the shared completion-loop behavior must update both transports or
# record the deliberate divergence.


def _frozen_stall_clock(monkeypatch, *, sleep_advances=False):
    clock = {"t": 1000.0}

    def _sleep(seconds=0.0, *_):
        # Opt-in: a poll's sleep is the scripted event that advances fake time, so
        # a RESULT_GRACE_S read-back expires in order without a real wait.
        if sleep_advances:
            clock["t"] += seconds

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # wall co-bound stays frozen
        sleep = staticmethod(_sleep)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    return clock


def test_dev_stall_arms_at_launch_without_stop(tmp_path, monkeypatch):
    """A silent dev/review turn is bounded even if no Stop hook ever arrives.

    Ablation target: restore launch initialization of ``stall_deadline`` and
    ``last_activity`` to ``None`` and this test times out with zero stall nudges.
    """
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    log_path = adapter.logs_dir / "3-1-dev-1.log"
    log_path.write_bytes(b"launch baseline\n")
    clock = _frozen_stall_clock(monkeypatch)

    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)

    def advance(call_n):
        clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert (result.status, [text for _, text in mux.sent]) == (
        "stalled",
        [generic.STALL_NUDGE_TEXT] * 2,
    )
    assert heartbeats[0]["stall_armed"] is True


def test_dev_activity_rearms_launch_stall_grace(tmp_path, monkeypatch):
    """Two productive launch ticks re-arm grace; the first silent full grace stalls.

    Ablation target: restore a disarmed launch deadline and this no-Stop test
    reaches the wall timeout instead of tracking activity and stalling on call 3.
    """
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    log_path = adapter.logs_dir / "3-1-dev-1.log"
    log_path.write_bytes(b"launch baseline\n")
    clock = _frozen_stall_clock(monkeypatch)

    def advance_and_stream(call_n):
        clock["t"] += 11.0
        if call_n <= 2:
            with log_path.open("ab") as stream:
                stream.write(b"productive tick\n")

    adapter.watcher = _ScriptedWatcher([], on_call=advance_and_stream)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "stalled"
    assert adapter.watcher.calls == 3
    assert mux.sent == []


def test_dev_stall_nudge_send_failure_reaches_liveness_verdict(tmp_path, monkeypatch):
    """A failed launch-stall nudge defers the verdict to the next liveness probe.

    Ablation target: remove the stall-nudge ``MultiplexerError`` guard and this
    test fails on ``window gone`` before the ordinary crash path can run.
    """
    mux = _UnitMux()

    def fail_send(window_id, text):
        mux.sent.append((window_id, text))
        raise MultiplexerError("window gone")

    mux.send_text = fail_send
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    result_reads: list[bool] = []
    real_result_json = adapter._result_json

    def spy_result_json(handle, spec, *, wait):
        result_reads.append(wait)
        return real_result_json(handle, spec, wait=wait)

    monkeypatch.setattr(adapter, "_result_json", spy_result_json)
    clock = _frozen_stall_clock(monkeypatch)
    alive = iter((True, False))
    adapter._window_alive = lambda handle: next(alive)

    def cross_first_grace(call_n):
        if call_n == 1:
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher([], on_call=cross_first_grace)
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    )

    assert result.status == "crashed"
    assert mux.sent == [("@1", generic.STALL_NUDGE_TEXT)]
    assert adapter.watcher.calls == 2
    assert result_reads == [False]  # dead-window _final performed ordinary artifact read-back
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed")  # DW-449
    assert (failed["nudge"], failed["error"]) == ("stall", "MultiplexerError: window gone")


def test_resultless_stop_nudge_send_failure_reaches_liveness_verdict(tmp_path, monkeypatch):
    """A failed result-less-Stop nudge also leaves liveness in charge of verdicts.

    Ablation target: remove the result-less-Stop ``MultiplexerError`` guard and
    this test fails on ``window gone`` instead of returning the crash verdict.
    """
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux()

    def fail_send(window_id, text):
        mux.sent.append((window_id, text))
        raise MultiplexerError("window gone")

    mux.send_text = fail_send
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._stop_nudges = 1
    result_reads: list[bool] = []

    def no_result(handle, spec, *, wait):
        result_reads.append(wait)
        return None

    monkeypatch.setattr(adapter, "_result_json", no_result)
    adapter._window_alive = lambda handle: False
    _frozen_stall_clock(monkeypatch)
    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl"), None]
    )

    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    )

    assert result.status == "crashed"
    assert mux.sent == [("@1", generic.NUDGE_TEXT)]
    assert adapter.watcher.calls == 2
    assert result_reads == [True, False]  # Stop await, then dead-window artifact read-back
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed")  # DW-449
    assert (failed["nudge"], failed["error"]) == ("stop", "MultiplexerError: window gone")


def test_failed_stall_nudge_is_not_counted_as_sent(tmp_path, monkeypatch):
    """DW-449: a stall nudge whose send raised is never reported as sent — a
    `nudge-send-failed` crumb names it and heartbeat.json shows
    `stall_nudges_sent=0`, `stall_nudges_failed=1`. The verdict inputs are
    unchanged: the grace re-arms, the attempt spends `stall_nudges_left`, and
    the #727 pre-nudge activity window closes on the ATTEMPT. `send_text` pastes
    and presses Enter in separate calls, so a raise can follow a delivered
    paste: the pane growing with that echo must not be credited as work.

    Ablation: count the failure in `stall_nudges_sent` and the heartbeat
    assertion fails; drop `stall_nudges_failed` from the pane-frame gate and
    `produced_work` reads True; drop the crumb and its assertion fails."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    mux = _UnitMux()

    def fail_send(window_id, text):
        # the paste landed, then the Enter call raised
        mux.sent.append((window_id, text))
        raise MultiplexerError("window gone")

    mux.send_text = fail_send
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 1
    alive = {"v": True}
    adapter._window_alive = lambda handle: alive["v"]
    log = _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)

    def script(call_n):
        if call_n == 1:
            clock["t"] += 41.0  # grace elapses in silence -> the (failing) nudge
        elif call_n == 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S + 1.0  # next heartbeat is due
            _grow(log, b"\n> \nNo, exit\nGoodbye.\n")  # the pasted nudge's echo
        else:
            alive["v"] = False  # window dead next tick

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=1000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "crashed"
    assert [text for _, text in mux.sent] == [generic.STALL_NUDGE_TEXT]  # attempted once
    counts = [(hb["stall_nudges_sent"], hb["stall_nudges_failed"]) for hb in heartbeats]
    assert counts[0] == (0, 0)  # before the attempt
    assert len(counts) >= 2 and set(counts[1:]) == {(0, 1)}  # every heartbeat after it
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed")
    assert (failed["nudge"], failed["error"]) == ("stall", "MultiplexerError: window gone")
    assert result.produced_work is False  # growth after a failed attempt is not work


def test_dev_result_less_stop_awaits_reinvocation_then_completes(tmp_path, monkeypatch):
    """A dev session that ends its turn awaiting a background process emits a
    result-less Stop, then a later Stop once the work lands. With grace > 0 the
    first Stop must NOT stall; the second (carrying the terminal spec) completes."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)  # don't sit out the per-Stop await
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    assert adapter._stall_grace_s > 0

    def flush_terminal_spec(call_n):
        # spec only finalizes on the second turn-end, after the background run
        if call_n == 2:
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # yielded to await bg run
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # re-invoked, finished
        ],
        on_call=flush_terminal_spec,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"


def test_dev_idle_result_is_ignored_while_window_alive(tmp_path, monkeypatch):
    """A terminal artifact observed on an idle tick while the window is alive is
    advisory only — the agent may still be mid-turn (returning early would let
    run()'s finally-kill terminate it). Completion waits for the next Stop."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: True

    def flush_terminal_spec(call_n):
        if call_n == 2:  # idle tick after a result-less Stop, before final turn-end
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # arms the grace window
            None,  # idle tick: artifact on disk, window alive -> must keep waiting
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # authoritative turn-end
        ],
        on_call=flush_terminal_spec,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert adapter.watcher.calls == 3  # completed on the Stop, not the idle tick


def test_dev_grace_result_does_not_complete_while_window_alive(tmp_path, monkeypatch):
    """Grace expiry under a live window must not upgrade to completed on artifact
    presence — the stall verdict stands until a Stop or window death vouches."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True

    clock = {"t": 1000.0}

    class _Clock:  # scoped shim so we don't mutate the real time module
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def flush_terminal_spec(call_n):
        if call_n == 2:  # artifact lands, then the grace window expires in silence
            clock["t"] += 11.0
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],
        on_call=flush_terminal_spec,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "stalled"
    assert result.result_json is None


def test_dev_window_death_with_artifact_completes(tmp_path, monkeypatch):
    """Window death is authoritative: a terminal artifact on disk when the window
    is gone upgrades the crash fallback to completed."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )

    adapter.watcher = _ScriptedWatcher([None])  # no hook event, window already gone

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.result_json["status"] == "done"


def test_dev_stalls_when_grace_elapses_without_reinvocation(tmp_path, monkeypatch):
    """A result-less Stop with no re-invocation before the grace window elapses is
    a genuine stall — the grace must not hang until the session timeout."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0  # isolate the grace-expiry stall from the wake-nudge path
    adapter._window_alive = lambda handle: True  # window still up, just idle

    clock = {"t": 1000.0}

    class _Clock:  # scoped shim so we don't mutate the real time module
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def advance_past_grace(call_n):
        if call_n == 2:  # after the result-less Stop armed the window
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],  # then None forever
        on_call=advance_past_grace,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"


def test_dev_grace_expiry_rechecks_liveness_and_honors_just_dead_window(tmp_path, monkeypatch):
    """A window that dies in the gap between the top-of-tick liveness probe and the
    grace-expiry stall return must flow through the crash path — window death is
    authoritative, so its just-flushed artifact is honored (completed), not
    discarded by the stall's accept_result=False."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0

    # alive at the top-of-tick probe (call 1), dead at the pre-stall re-probe (call 2)
    alive_calls = {"n": 0}

    def flaky_alive(handle):
        alive_calls["n"] += 1
        return alive_calls["n"] == 1

    adapter._window_alive = flaky_alive

    clock = {"t": 1000.0}

    class _Clock:  # scoped shim so we don't mutate the real time module
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def flush_terminal_spec(call_n):
        if call_n == 2:  # artifact lands, then the grace window expires in silence
            clock["t"] += 11.0
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],
        on_call=flush_terminal_spec,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert alive_calls["n"] == 2  # top-of-tick probe + pre-stall re-probe


def test_dev_grace_expiry_stall_recheck_transport_error_still_stalls(tmp_path, monkeypatch):
    """A transport error on the pre-stall liveness re-probe is not proof of death
    (as at the top of the tick): the verdict falls through to stalled rather than
    crashing on the hiccup."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0

    alive_calls = {"n": 0}

    def flaky_alive(handle):
        alive_calls["n"] += 1
        if alive_calls["n"] == 1:
            return True  # top-of-tick probe
        raise MultiplexerError("tmux hang")  # pre-stall re-probe

    adapter._window_alive = flaky_alive

    clock = {"t": 1000.0}

    class _Clock:  # scoped shim so we don't mutate the real time module
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def advance_past_grace(call_n):
        if call_n == 2:
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],
        on_call=advance_past_grace,
    )

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "stalled"
    assert result.result_json is None
    assert alive_calls["n"] == 2  # probe raised on the re-check, fell through to stall
    # DW-454: the verdict reached with liveness unknown leaves a crumb
    (failed,) = _lifecycle_events(adapter, "liveness-probe-failed")
    assert failed["site"] == "stall"
    assert failed["error"] == "MultiplexerError: tmux hang"


def test_dev_log_activity_keeps_grace_window_alive(tmp_path, monkeypatch):
    """A session still streaming to the tee'd pane log is working, not stalled:
    pane growth must re-arm the grace window even with no fresh Stop, so only
    genuine silence for the full grace trips a stall (the Mode-2 regression — a
    long productive turn building a diff / launching review subagents)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0  # isolate the activity re-arm from the wake-nudge path
    adapter._window_alive = lambda handle: True

    log_path = adapter.logs_dir / "3-1-dev-1.log"
    log_path.write_bytes(b"start\n")  # baseline captured when the window arms

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def tick(call_n):
        # call 1 yields the result-less Stop that arms the window. Each later idle
        # tick advances the clock past the grace; calls 2-3 ALSO grow the pane log
        # (active -> must not stall), call 4+ stays silent (-> stall).
        if call_n >= 2:
            clock["t"] += 11.0
        if 2 <= call_n <= 3:
            with log_path.open("ab") as f:
                f.write(b"working\n")

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],  # then None forever
        on_call=tick,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    # Pre-fix this stalls at call 2; the activity re-arm carries it to the first
    # silent tick (call 4) before the genuine stall.
    assert result.status == "stalled"
    assert adapter.watcher.calls == 4


def test_dev_grace_expiry_nudges_awake_before_stalling(tmp_path, monkeypatch):
    """bmad-loop can't re-invoke a turn ended to await a background process, so an
    idle dev session is woken with up to dev_stall_nudges wake nudges on grace
    expiry before it is declared stalled (the Mode-1 fix)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    sent: list[str] = []
    adapter.send_text = lambda handle, text: sent.append(text)

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def advance(call_n):
        if call_n >= 2:  # every idle tick after the result-less Stop armed the window
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],  # then None forever
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    # two wake nudges spent (silent through both grace windows), then the stall
    assert sent == [generic.STALL_NUDGE_TEXT, generic.STALL_NUDGE_TEXT]


def test_dev_stall_nudge_wakes_session_that_then_completes(tmp_path, monkeypatch):
    """A wake nudge that the session answers (a fresh Stop carrying the terminal
    spec) completes the session — the nudge served as the missing re-invocation."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    sent: list[str] = []
    adapter.send_text = lambda handle, text: sent.append(text)

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def script(call_n):
        if call_n == 2:  # idle tick: push past the grace so the nudge fires
            clock["t"] += 11.0
        if call_n == 3:  # the session answered the nudge and landed its spec
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # ended turn to await bg run
            None,  # idle gap -> grace expires -> wake nudge
            _stop_event("3-1-dev-1", "sess", "/run/events.jsonl"),  # woke, finished
        ],
        on_call=script,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert sent == [generic.STALL_NUDGE_TEXT]  # one nudge was enough to wake it


def _capped_spec(tmp_path, cap: int) -> SessionSpec:
    """A workflow-session spec: same shape as _dev_spec but with the monotonic
    stall-nudge cap the engine sets for injected plugin workflows."""
    return SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/tea-automate 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1"},
        stall_nudges_cap=cap,
    )


def _stall_loop_adapter(tmp_path, monkeypatch):
    """Adapter + clock + sent-nudge recorder for driving the refill loop: a
    session that answers every wake nudge with a fresh result-less Stop."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    sent: list[str] = []
    adapter.send_text = lambda handle, text: sent.append(text)

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    return adapter, impl, clock, sent


def test_workflow_cap_bounds_refilled_stall_nudges(tmp_path, monkeypatch):
    """The completion-signal livelock: a session that answers every wake nudge
    with a fresh result-less Stop gets its per-silence budget refilled each time
    and can ride the loop until session timeout. A capped spec (what the engine
    sets for injected workflow sessions) bounds the TOTAL nudges ever sent:
    exactly cap sends, then stalled."""
    adapter, _, clock, sent = _stall_loop_adapter(tmp_path, monkeypatch)

    def advance(call_n):
        if call_n >= 2:
            clock["t"] += 11.0

    stop = _stop_event("3-1-dev-1", "sess", "/run/events.jsonl")
    adapter.watcher = _ScriptedWatcher(
        # each None is an idle tick past the grace -> a nudge; each fresh Stop is
        # the session answering result-less -> the per-silence budget refills
        [stop, None, stop, None, stop, None],
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _capped_spec(tmp_path, cap=2))
    assert result.status == "stalled"
    assert sent == [generic.STALL_NUDGE_TEXT] * 2


def test_workflow_cap_counts_failed_stall_nudge_attempts(tmp_path, monkeypatch):
    """DW-449 keeps the cap bound: a failed send is no longer counted as SENT, but
    the cap counts ATTEMPTS, so a transport that always fails still hits it after
    exactly cap attempts — never an unbounded refill loop.

    Ablation: check the cap against `stall_nudges_sent` alone and this rides the
    refills (more than 2 attempts)."""
    adapter, _, clock, sent = _stall_loop_adapter(tmp_path, monkeypatch)

    def fail_send(handle, text):
        sent.append(text)
        raise MultiplexerError("window gone")

    adapter.send_text = fail_send

    def advance(call_n):
        if call_n >= 2:
            clock["t"] += 11.0

    stop = _stop_event("3-1-dev-1", "sess", "/run/events.jsonl")
    adapter.watcher = _ScriptedWatcher(
        [stop, None, stop, None, stop, None],
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _capped_spec(tmp_path, cap=2))
    assert result.status == "stalled"
    assert sent == [generic.STALL_NUDGE_TEXT] * 2
    assert len(_lifecycle_events(adapter, "nudge-send-failed")) == 2


def test_uncapped_spec_keeps_refilling_nudges_past_cap(tmp_path, monkeypatch):
    """cap=None (the raw SessionSpec default — the engine now caps every
    session it drives, dev/review included) preserves the uncapped adapter
    contract byte-identical: every fresh Stop restores the budget and nudging
    continues past any cap, bounded only by spec.timeout_s."""
    adapter, _, clock, sent = _stall_loop_adapter(tmp_path, monkeypatch)

    def advance(call_n):
        if call_n >= 2:
            clock["t"] += 11.0

    stop = _stop_event("3-1-dev-1", "sess", "/run/events.jsonl")
    adapter.watcher = _ScriptedWatcher(
        [stop, None, stop, None, stop, None],  # then None forever
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    # one nudge per refilled silence cycle, then the final budget (2) drains in
    # genuine silence: 4 total sends, strictly more than a cap of 2 would allow
    assert sent == [generic.STALL_NUDGE_TEXT] * 4


def test_capped_session_still_completes_when_marker_lands_late(tmp_path, monkeypatch):
    """Exhausting the cap must not discard a session whose completion marker
    lands afterwards: the marker plus its turn-end Stop still complete the
    session (a bare marker under a live window is advisory — only the Stop,
    the authoritative signal, seals it)."""
    adapter, impl, clock, sent = _stall_loop_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n >= 2:
            clock["t"] += 11.0
        if call_n == 4:  # after the cap was spent: the marker finally lands
            (impl / "bmad-dev-auto-result-3-1-tea.automate-1.md").write_text(
                "---\nstatus: done\n---\n"
            )

    stop = _stop_event("3-1-dev-1", "sess", "/run/events.jsonl")
    adapter.watcher = _ScriptedWatcher(
        [stop, None, stop, stop],  # nudge -> answered result-less -> final turn-end
        on_call=script,
    )
    result = adapter.wait_for_completion(_dev_handle(), _capped_spec(tmp_path, cap=1))
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert sent == [generic.STALL_NUDGE_TEXT]  # the cap was already exhausted


# ---------------------- timeout instrumentation + wall-clock co-bound (#157)
#
# The #157 timeout fired with zero record of when the adapter declared it, and
# a host suspend (macOS sleep) freezing time.monotonic() could silently extend
# the deadline by the nap's length. The fire moment now stamps the result and
# a session-lifecycle.jsonl line, a wall-clock co-bound fires through a frozen
# monotonic clock (but may never EXTEND the deadline), and each tick tops up a
# throttled heartbeat.json whose staleness diagnoses a frozen orchestrator.
#
# Contract parity: test_opencode_http.py holds identically named tests over the
# HTTP transport. A behavior change here must land in both or record the
# divergence.


def _timeout_clock_adapter(tmp_path, monkeypatch):
    """Adapter + independently steerable monotonic/wall clocks for driving the
    timeout-fire path. The window stays alive and no hook event ever arrives,
    so only a clock crossing its deadline can end the wait."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: True

    clock = {"mono": 1000.0, "wall": 5000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["mono"])
        time = staticmethod(lambda: clock["wall"])
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    return adapter, clock


def _short_spec(tmp_path, timeout_s=30.0) -> SessionSpec:
    return SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1"},
        timeout_s=timeout_s,
    )


def test_timeout_monotonic_expiry_is_instrumented(tmp_path, monkeypatch):
    """A plain monotonic expiry records WHEN and BY WHICH CLOCK the deadline
    was declared elapsed: fields on the result plus exactly one timeout-fired
    line in session-lifecycle.jsonl."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)

    def advance(call_n):
        clock["mono"] += 11.0  # wall frozen: only the monotonic clock expires

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert result.status == "timeout"
    assert result.timeout_expired_clock == "monotonic"
    assert result.timeout_fired_at == 5000.0  # the fake wall clock at fire time
    fired = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "timeout-fired"]
    assert len(fired) == 1
    assert fired[0]["expired_clock"] == "monotonic"
    assert fired[0]["timeout_s"] == 30.0
    assert fired[0]["mono_remaining_s"] <= 0
    assert fired[0]["probe_failures"] == 0  # every probe answered (DW-447)


def test_timeout_fires_on_wall_clock_when_monotonic_frozen(tmp_path, monkeypatch):
    """The #157 suspend signature: time.monotonic() stands still through a host
    suspend, so the monotonic deadline alone would stretch the session by the
    nap's length. The wall-clock co-bound fires anyway, and the wall-only
    expiry (monotonic time still to spare) is stamped as the evidence."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)

    def advance(call_n):
        clock["wall"] += 11.0  # suspended host: wall counts on, monotonic frozen

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert result.status == "timeout"
    assert result.timeout_expired_clock == "wall"
    (fired,) = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "timeout-fired"]
    assert fired["expired_clock"] == "wall"
    assert fired["mono_remaining_s"] == 30.0  # the frozen clock never advanced


def test_timeout_wall_clock_step_back_cannot_extend_deadline(tmp_path, monkeypatch):
    """The co-bound may only EXPIRE the deadline, never stretch it: a wall
    clock stepped backward (an NTP correction) leaves the monotonic expiry on
    its original schedule."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)

    def advance(call_n):
        clock["mono"] += 11.0
        clock["wall"] -= 3600.0  # NTP step-back: must change nothing

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert result.status == "timeout"
    assert result.timeout_expired_clock == "monotonic"
    assert adapter.watcher.calls == 3  # same tick count as an untouched wall clock


def test_heartbeat_written_and_throttled(tmp_path, monkeypatch):
    """Each tick tops up tasks/<id>/heartbeat.json with the loop's view of the
    session — but at most once per HEARTBEAT_INTERVAL_S: two ticks inside one
    interval produce one write."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    (adapter.tasks_dir / "3-1-dev-1").mkdir()  # start_session creates it in production

    writes: list[dict] = []
    real_write = adapter._write_heartbeat

    def spy(task_id, payload):
        writes.append(payload)
        real_write(task_id, payload)

    adapter._write_heartbeat = spy

    def advance(call_n):
        if call_n == 1:
            clock["mono"] += 1.0  # next tick lands inside the same interval
        elif call_n == 2:
            clock["mono"] += generic.HEARTBEAT_INTERVAL_S + 10.0  # crosses it
        else:
            clock["mono"] += 1000.0  # past spec.timeout_s: end the loop

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))
    assert result.status == "timeout"
    assert writes[0] == {
        "ts": 5000.0,
        "remaining_s": 100.0,
        "stall_armed": True,
        "stall_nudges_sent": 0,
        "transcript_idle_s": None,  # no hook event has named a transcript (#680)
        # DW-447/DW-449/DW-452: the running liveness-probe failure streak, the
        # failed stall-nudge attempts and the usage-sample failure streak. A
        # deliberate divergence from test_opencode_http.py's twin: those DWs
        # scoped the opencode-http loop out, so its heartbeat carries none.
        "stall_nudges_failed": 0,
        "probe_failures": 0,
        "usage_sample_failures": 0,
        "foreign_hook_events": 0,  # no nested CLI's events were dropped (#767)
        "stop_yields_ignored": 0,  # no Stop was a subagent yield (DW-548)
    }
    assert [w["remaining_s"] for w in writes] == [100.0, 59.0]  # tick 2 was throttled
    hb = json.loads((adapter.tasks_dir / "3-1-dev-1" / "heartbeat.json").read_text())
    assert hb == writes[-1]  # the on-disk file is the last overwrite


def test_lifecycle_and_heartbeat_write_failure_is_swallowed(tmp_path):
    """Like the resultless-stop breadcrumb: pure observability, so an
    unwritable tasks dir must never break the completion loop."""
    adapter, _ = make_dev_adapter(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the tasks dir should be")
    adapter.tasks_dir = blocker / "tasks"  # any write under it raises OSError
    adapter._note_lifecycle("3-1-dev-1", "timeout-fired", expired_clock="wall")  # must not raise
    adapter._write_heartbeat("3-1-dev-1", {"ts": 0.0})  # must not raise


# ------------------------------ in-session hard-stop poll (#319)
#
# `bmad-loop stop` lodges a mode-aware stop-request.json before it signals, so a
# stop reaches a session on platforms where the engine's SIGTERM never arrives.
# The wait loop reads that file twice per iteration and returns the non-completion
# `aborted` verdict; the engine raises RunStopped off it. The adapter never
# unlinks the file — the engine consumes it, and must still see it to attribute
# the stop.
#
# Contract parity: test_opencode_http.py holds the same pair over the HTTP
# transport. A behavior change here must land in both or record the divergence.


def _lodge_stop_request(adapter, mode: str) -> Path:
    """Lodge a stop request of ``mode`` on this run's control-file channel, as
    ``bmad-loop stop`` does. Written directly rather than through
    ``runs._write_stop_request`` so the adapter's read stays pinned to the
    on-disk shape, not to the writer's guards."""
    adapter.run_dir.mkdir(parents=True, exist_ok=True)
    path = adapter.run_dir / runs.STOP_REQUEST_FILE
    path.write_text(
        json.dumps({"requested_at": "2026-08-22T00:00:00", "mode": mode}), encoding="utf-8"
    )
    return path


def test_wait_aborts_on_hard_stop_request(tmp_path, monkeypatch):
    """A hard stop pending on the channel ends the wait on its very next
    iteration with the non-completion ``aborted`` verdict — no artifact
    read-back (that rescue is `_post_kill_reconcile`'s job) and no timeout burn.

    The abort fires before the loop ever reaches its event source, so the
    steerable clock never advances: the pass is deterministic, not a race.

    Ablation: delete the `_hard_stop_requested()` arm from `wait_for_completion`
    and the clock runs the session to its scripted `timeout` verdict instead —
    proven red once, then restored.
    """
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    request = _lodge_stop_request(adapter, "hard")

    def advance(call_n):
        clock["mono"] += 11.0  # only reached if the abort arm is gone

    adapter.watcher = _ScriptedWatcher([], on_call=advance)

    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))

    assert result.status == "aborted"
    assert result.result_json is None  # an abort is never a completion path
    assert adapter.watcher.calls == 0  # aborted before the first event wait
    fired = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "stop-abort-fired"]
    assert len(fired) == 1
    # The engine consumes the request when it raises; an adapter that unlinked it
    # would leave the engine unable to attribute the stop.
    assert request.is_file()


def test_wait_polls_the_hard_stop_channel_after_the_event_wait_too(tmp_path, monkeypatch):
    """The arm at the top of the loop is not enough by itself. Between it and its
    next run sit the loop's own 5s wait *and* whichever dispatch leg the event
    selects — a `_window_alive` or `send_text` bounded only by TMUX_TIMEOUT_S (30s),
    or a `_result_json(wait=True)` that waits RESULT_GRACE_S (15s) for an artifact.
    That last one outlasts `stop_run`'s 10s grace window on a perfectly healthy box.
    Polling again straight after the wait leaves at most one leg between two checks.

    The request is lodged *during* the event wait, so it is absent at the
    top-of-loop check and present immediately after — the exact interval this
    second poll exists to cover.

    It does not make the interval unconditionally short, and the prose no longer
    claims it does: an in-flight subprocess cannot be interrupted from this thread,
    so a leg that outlasts the window still degrades to the force-kill backstop.

    Ablation: delete the second `_hard_stop_requested()` arm (the one just below
    `watcher.wait_for`) -> `_window_alive` is called, because the loop enters the
    `event is None` dispatch leg and only notices the request on its next
    iteration. The verdict stays `aborted` either way, which is exactly why the
    dispatch spy is the assertion carrying the proof and the status is not."""
    adapter, _clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    alive_calls: list[int] = []
    adapter._window_alive = lambda handle: (alive_calls.append(1), True)[1]

    lodged: list[str] = []

    def _lodge_during_the_wait(_call_n):
        if not lodged:
            lodged.append("hard")
            _lodge_stop_request(adapter, "hard")

    adapter.watcher = _ScriptedWatcher([], on_call=_lodge_during_the_wait)

    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))

    assert result.status == "aborted"
    assert lodged == ["hard"]  # the interleave really happened
    assert adapter.watcher.calls == 1  # caught on the same iteration, not the next
    assert alive_calls == []  # never entered the dispatch leg below the wait


def _lodge_owner_stop_request(tmp_path, mode: str) -> Path:
    """Lodge a stop request in a *different* run dir and publish it as the owning
    run, the way `stop <parent-id>` reaches a nested auto-sweep child: the request
    lands in the parent's dir while the child's own stays empty."""
    owner = tmp_path / ".bmad-loop" / "runs" / "parent-run"
    owner.mkdir(parents=True, exist_ok=True)
    (owner / runs.STOP_REQUEST_FILE).write_text(
        json.dumps({"requested_at": "2026-08-22T00:00:00", "mode": mode}), encoding="utf-8"
    )
    return owner


def test_wait_aborts_on_owning_runs_hard_stop_request(tmp_path, monkeypatch):
    """A nested auto-sweep child aborts on the *parent's* hard request (#319).

    The child mints its own run dir, so `stop <parent-id>` writes a file this
    adapter would otherwise never read — and on native Windows, where the shared
    SIGTERM cannot land, that left the parent stop force-killing blind. The poll now
    reads the owning run's channel too.

    Ablation: drop the owner leg from `_hard_stop_requested` and the clock runs the
    session to its scripted `timeout` verdict instead."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    owner = _lodge_owner_stop_request(tmp_path, "hard")
    assert not (adapter.run_dir / runs.STOP_REQUEST_FILE).exists()  # child's own is empty

    def advance(call_n):
        clock["mono"] += 11.0  # only reached if the owner leg is gone

    adapter.watcher = _ScriptedWatcher([], on_call=advance)

    token = runs.set_owner_run_dir(owner)
    try:
        result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    finally:
        runs.reset_owner_run_dir(token)

    assert result.status == "aborted"
    assert result.result_json is None
    assert adapter.watcher.calls == 0
    # The child never consumes the parent's file — the parent's own hard arm must
    # still find it to record and attribute the stop.
    assert (owner / runs.STOP_REQUEST_FILE).is_file()


def test_wait_ignores_owning_runs_graceful_stop_request(tmp_path, monkeypatch):
    """The mode-exact twin of the owner leg: graceful already suppresses a child
    sweep from *starting*, and letting one already in flight finish is what graceful
    means — so a graceful request on the owning run must not abort this session.

    Ablation: widen the owner leg to `is not None` and this reddens alone."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    owner = _lodge_owner_stop_request(tmp_path, "graceful")

    def advance(call_n):
        clock["mono"] += 11.0

    adapter.watcher = _ScriptedWatcher([], on_call=advance)

    token = runs.set_owner_run_dir(owner)
    try:
        result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    finally:
        runs.reset_owner_run_dir(token)

    assert result.status == "timeout"  # ran on, exactly as with no request at all


def test_hard_stop_requested_falls_back_to_own_dir_outside_any_run(tmp_path, monkeypatch):
    """With no owning run published — a standalone adapter, as in probes and most
    tests — the predicate is its own dir alone, and answers without raising."""
    adapter, _clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    assert runs.owner_run_dir() is None
    assert adapter._hard_stop_requested() is False
    _lodge_stop_request(adapter, "hard")
    assert adapter._hard_stop_requested() is True


def test_wait_ignores_graceful_stop_request(tmp_path, monkeypatch):
    """Graceful means *finish the in-flight item*, so a graceful request pending
    on the same channel must not touch a running session — only ``hard`` aborts.
    Since every pre-#319 (modeless) body reads graceful, this is the back-compat
    pin for the in-session poll as well.

    Ablation: widen the adapter's check to any pending request (drop the
    ``== "hard"`` comparison in `_hard_stop_requested`) and this test reddens
    with an `aborted` verdict.
    """
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: True
    _lodge_stop_request(adapter, "graceful")
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    adapter.watcher = _ScriptedWatcher([_stop_event("3-1-dev-1", "sess", "/t.jsonl")])

    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert not _lifecycle_lines(adapter) or not [
        ln for ln in _lifecycle_lines(adapter) if ln["event"] == "stop-abort-fired"
    ]


# ------------------------------ mid-session token-budget guard (#158)
#
# The wait loop samples cumulative weighted usage on the heartbeat cadence and
# trips AT MOST ONCE per session on crossing spec.token_budget: warn =
# ATTENTION + lifecycle breadcrumb only; enforce = wrap-up nudge + a monotonic
# grace window, then an over_budget exit that never accepts an on-disk
# artifact under a live window. Driven with a scripted watcher, a steerable
# clock (ticks advance past HEARTBEAT_INTERVAL_S to cross the throttle), and a
# real claude-jsonl transcript file.
#
# Contract parity: test_opencode_http.py holds identically named tests over the
# HTTP transport. A behavior change here must land in both or record the
# divergence.


def _write_claude_transcript(path: Path, input_tokens: int) -> None:
    entry = {
        "type": "assistant",
        "message": {
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            }
        },
    }
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")


def _budget_adapter(tmp_path, monkeypatch, usage_parser="claude-jsonl"):
    """Base adapter (result.json contract) + steerable clock + recorded nudges.
    Desktop notifications are off so gates.notify only appends the ATTENTION
    file under the run dir."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    profile = dataclasses.replace(get_profile("claude"), usage_parser=usage_parser)
    adapter = GenericTmuxAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy(), notify=NotifyPolicy(desktop=False, file=True)),
        profile=profile,
    )
    adapter._window_alive = lambda handle: True
    # A crashed verdict asks the mux whether the session vanished (#489); without
    # this stand-in that probe reaches the host tmux server (DW-568).
    adapter.mux = _UnitMux()
    sent: list[str] = []
    adapter.send_text = lambda handle, text: sent.append(text)
    (adapter.tasks_dir / "b-1").mkdir()

    # wall starts frozen at 0 (the session's #157 co-bound never fires) but is
    # steerable so the budget-grace wall co-bound can be driven independently.
    clock = {"t": 1000.0, "wall": 0.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: clock["wall"])
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    return adapter, clock, sent


def _budget_handle() -> SessionHandle:
    return SessionHandle(task_id="b-1", native_id="@1", launched_ns=0)


def _budget_spec(tmp_path, mode="enforce", budget=1000, grace_s=50.0, timeout_s=100_000.0):
    return SessionSpec(
        task_id="b-1",
        role="dev",
        prompt="p",
        cwd=tmp_path,
        timeout_s=timeout_s,
        token_budget=budget,
        token_budget_mode=mode,
        token_budget_grace_s=grace_s,
        cache_read_weight=0.1,
    )


def _start_event(transcript_path):
    return HookEvent(
        ts=1,
        event="SessionStart",
        task_id="b-1",
        session_id="sess",
        transcript_path=str(transcript_path),
        path=Path("x"),
    )


def _advance_31(clock):
    """on_call hook: every tick after the SessionStart crosses the heartbeat
    throttle, so each watcher call is one sampling opportunity."""

    def advance(call_n):
        if call_n >= 2:
            clock["t"] += 31.0

    return advance


def test_budget_warn_trips_once_and_session_completes(tmp_path, monkeypatch):
    """Warn mode: one ATTENTION line + one budget-tripped breadcrumb, no nudge,
    no termination — the session runs to its natural end with budget_weighted
    on the result. The latch stops all further sampling."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    samples: list[str] = []
    real_tally = generic.tally_usage

    def spying_tally(parser, path):
        samples.append(str(path))
        return real_tally(parser, path)

    monkeypatch.setattr(generic, "tally_usage", spying_tally)

    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="warn"))

    assert result.status == "completed"
    assert result.result_json == {"ok": True}
    assert result.budget_weighted == 5000
    assert sent == []  # warn mode: no nudge
    assert samples == [str(transcript)]  # latched after the trip: no re-sampling
    attention = (adapter.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert len(attention.splitlines()) == 1
    tripped = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1
    assert tripped[0]["weighted"] == 5000
    assert tripped[0]["budget"] == 1000
    assert tripped[0]["mode"] == "warn"


def test_budget_guard_arms_after_codex_resolution(tmp_path, monkeypatch):
    """A codex session whose hooks carry no transcript path used to leave the
    mid-session budget guard blind (it samples the loop's transcript). Resolved
    by id at SessionStart, the guard samples the rollout and trips.

    Ablation: delete the intake `try_resolve()` call and this fails — nothing
    is sampled, so no trip and budget_weighted is None."""
    home = _codex_home(tmp_path, monkeypatch)
    _write_codex_rollout(home, input_tokens=5000, output_tokens=0)
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch, usage_parser="codex-rollout")
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}', encoding="utf-8")
    start = HookEvent(
        ts=1,
        event="SessionStart",
        task_id="b-1",
        session_id=CODEX_SESSION,
        transcript_path=None,
        path=Path("x"),
    )
    adapter.watcher = _ScriptedWatcher(
        [start, None, None, _stop_event("b-1", CODEX_SESSION, None)],
        on_call=_advance_31(clock),
    )

    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="warn"))

    assert result.status == "completed"
    assert result.budget_weighted == 5000
    tripped = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1


def test_budget_guard_arms_when_rollout_appears_mid_turn(tmp_path, monkeypatch):
    """SessionStart came before its rollout existed, and the turn sends no
    further hook event: the heartbeat retries the by-id lookup, so the guard
    samples the rollout and trips before Stop.

    Ablation: delete the heartbeat's `try_resolve()` call and this fails —
    the rollout is found only at Stop, after the last sample."""
    home = _codex_home(tmp_path, monkeypatch)
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch, usage_parser="codex-rollout")
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}', encoding="utf-8")
    start = HookEvent(
        ts=1,
        event="SessionStart",
        task_id="b-1",
        session_id=CODEX_SESSION,
        transcript_path=None,
        path=Path("x"),
    )
    advance = _advance_31(clock)

    def advance_and_create(call_n):
        advance(call_n)
        if call_n == 2:
            _write_codex_rollout(home, input_tokens=5000, output_tokens=0)

    adapter.watcher = _ScriptedWatcher(
        [start, None, None, _stop_event("b-1", CODEX_SESSION, None)],
        on_call=advance_and_create,
    )

    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="warn"))

    assert result.status == "completed"
    assert result.budget_weighted == 5000
    tripped = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1


def test_budget_enforce_nudges_then_terminates_over_budget(tmp_path, monkeypatch):
    """Enforce mode: BUDGET_NUDGE_TEXT at trip, then grace expiry under a live
    window ends over_budget WITHOUT accepting the on-disk artifact (#48/#53)."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    # a result on disk must NOT upgrade the over_budget exit: live-window distrust
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=50.0)
    )

    assert result.status == "over_budget"
    assert result.result_json is None
    assert result.budget_weighted == 5000
    assert sent == [generic.BUDGET_NUDGE_TEXT]
    attention = (adapter.run_dir / "ATTENTION").read_text(encoding="utf-8")
    assert len(attention.splitlines()) == 1
    # the verdict leaves a breadcrumb, like timeout-fired (#157 forensics)
    fired = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "over-budget-fired"]
    assert len(fired) == 1
    assert fired[0]["weighted"] == 5000
    assert fired[0]["budget"] == 1000
    assert fired[0]["zero_grace"] is False
    assert fired[0]["liveness_unknown"] is False  # the expiry probe answered (DW-454)
    assert _lifecycle_events(adapter, "liveness-probe-failed", "b-1") == []


def test_budget_enforce_completion_within_grace_completes(tmp_path, monkeypatch):
    """A Stop with a result inside the grace window completes the session
    normally — budget_weighted still rides the completed result."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=100.0)
    )

    assert result.status == "completed"
    assert result.result_json == {"ok": True}
    assert result.budget_weighted == 5000
    assert sent == [generic.BUDGET_NUDGE_TEXT]


def test_budget_enforce_zero_grace_is_immediate_no_nudge(tmp_path, monkeypatch):
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=0.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5000
    assert sent == []  # zero grace: terminate at trip, no wrap-up nudge
    fired = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "over-budget-fired"]
    assert len(fired) == 1
    assert fired[0]["zero_grace"] is True
    assert fired[0]["liveness_unknown"] is False  # the trip probe answered (DW-454)


@pytest.mark.parametrize("grace_s", [0.0, 50.0], ids=["zero-grace", "grace-expiry"])
def test_budget_enforce_probe_fault_flags_liveness_unknown(tmp_path, monkeypatch, grace_s):
    """DW-454: when the over-budget liveness probe raises, the verdict is still
    `over_budget` (a transport fault is not proof of death), but the crumbs
    record that it was reached with liveness unknown: a `liveness-probe-failed`
    (`site="over-budget"`) and `over-budget-fired` with `liveness_unknown=True`.

    Ablation: drop the `_probe_liveness` crumb, or pin `liveness_unknown=False`,
    and this fails."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    def hung(handle):
        raise MultiplexerError("tmux hang")

    adapter._window_alive = hung
    # A SessionStart every tick is ignored by the loop and skips the no-event tick
    # probe, so the only liveness probe that runs is the over-budget one.
    adapter.watcher = _ScriptedWatcher([_start_event(transcript)] * 10, on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=grace_s)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5000
    (failed,) = _lifecycle_events(adapter, "liveness-probe-failed", "b-1")
    assert failed["site"] == "over-budget"
    assert failed["error"] == "MultiplexerError: tmux hang"
    (fired,) = _lifecycle_events(adapter, "over-budget-fired", "b-1")
    assert fired["zero_grace"] is (grace_s == 0.0)
    assert fired["liveness_unknown"] is True
    assert sent == ([] if grace_s == 0.0 else [generic.BUDGET_NUDGE_TEXT])


def test_budget_grace_expiry_reprobes_liveness_dead_window_is_crashed(tmp_path, monkeypatch):
    """Window death at grace expiry is authoritative: the existing crashed path
    (artifact honored) wins over the over_budget verdict.

    DW-568: the crash path's session-vanished probe stays on the stand-in mux, so
    no tmux/psmux argv is spawned. Ablation: drop `_budget_adapter`'s `_UnitMux` and
    the recorder catches `has-session`."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    real_run = subprocess.run
    mux_argv: list[list[str]] = []

    def recording_run(argv, *args, **kwargs):
        # Both tmux-family binaries share this seam; psmux is the win32 default.
        if Path(str(argv[0])).stem in {"tmux", "psmux"}:
            mux_argv.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", recording_run)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    alive_calls = {"n": 0}

    def flaky_alive(handle):
        alive_calls["n"] += 1
        return alive_calls["n"] <= 3  # alive through the grace, dead at the expiry re-probe

    adapter._window_alive = flaky_alive
    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=50.0)
    )

    assert result.status == "crashed"
    assert result.budget_weighted == 5000
    assert mux_argv == []


def test_budget_timeout_after_trip_carries_weighted(tmp_path, monkeypatch):
    """budget_weighted rides every post-trip exit — here the session times out
    inside a still-open grace window."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(),
        _budget_spec(tmp_path, mode="enforce", grace_s=1_000_000.0, timeout_s=100.0),
    )

    assert result.status == "timeout"
    assert result.budget_weighted == 5000
    assert sent == [generic.BUDGET_NUDGE_TEXT]


def test_budget_parser_none_is_inert(tmp_path, monkeypatch):
    """No usage signal (usage_parser \"none\") leaves the guard inert whatever
    the mode: the session never trips and completes normally."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch, usage_parser="none")
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=10_000_000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="enforce"))

    assert result.status == "completed"
    assert result.budget_weighted is None
    assert sent == []
    assert not (adapter.run_dir / "ATTENTION").exists()


def test_budget_mode_off_never_samples(tmp_path, monkeypatch):
    """Mode off: zero sampling — the transcript is never read despite huge
    usage, and behavior is byte-identical to today."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=10_000_000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    samples: list[str] = []
    monkeypatch.setattr(generic, "tally_usage", lambda parser, path: samples.append(str(path)))

    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="off"))

    assert result.status == "completed"
    assert result.budget_weighted is None
    assert samples == []  # the guard never read the transcript
    assert sent == []
    assert not (adapter.run_dir / "ATTENTION").exists()


def test_budget_sampling_oserror_is_inert(tmp_path, monkeypatch):
    """A failing usage read must never break the wait loop: the sample reads as
    None and the guard skips the tick."""
    adapter, _, _ = _budget_adapter(tmp_path, monkeypatch)

    def boom(parser, path):
        raise OSError("unreadable transcript")

    monkeypatch.setattr(generic, "tally_usage", boom)
    assert adapter._sample_weighted_usage("/t.jsonl", _budget_spec(tmp_path)) == (
        None,
        "OSError: unreadable transcript",
    )


def test_budget_sampling_survives_torn_transcript(tmp_path, monkeypatch):
    """The transcript is a LIVE file being appended mid-turn: a flush boundary
    can split a multibyte UTF-8 character, and the torn read raises
    UnicodeDecodeError (a ValueError, NOT an OSError). The sample tick must go
    inert — never crash the wait loop — and the session completes normally."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    entry = json.dumps({"message": {"usage": {"input_tokens": 5000}}})
    # valid entry, then a truncated multibyte sequence at the flush boundary
    transcript.write_bytes(entry.encode("utf-8") + b"\n\xe2\x82")
    weighted, fault = adapter._sample_weighted_usage(str(transcript), _budget_spec(tmp_path))
    assert weighted is None and fault is not None and fault.startswith("UnicodeDecodeError: ")

    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="enforce"))

    assert result.status == "completed"
    assert result.budget_weighted is None  # every sample tick was inert
    assert sent == []
    assert not (adapter.run_dir / "ATTENTION").exists()


@pytest.mark.parametrize("faults", [0, 3], ids=["healthy", "fault-streak"])
def test_budget_sampling_fault_streak_crumbs_transitions_only(tmp_path, monkeypatch, faults):
    """DW-452: a raising usage sample still reads as "no sample" (the session's
    verdict is unchanged), but its streak is crumbed at the transitions only — one
    `usage-sample-failed` (`error`) at failure 1 and one `usage-sample-recovered`
    (`failures=N`) at the first clean sample — and heartbeat.json carries the
    running count. A healthy session writes neither crumb.

    Ablation: drop either crumb call and the fault-streak row fails; crumb every
    failed sample and its single-crumb assertion does."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)
    samples = {"n": 0}

    def sample(path, spec):
        samples["n"] += 1
        if samples["n"] <= faults:
            return None, f"OSError: unreadable {samples['n']}"
        return 10, None

    adapter._sample_weighted_usage = sample
    transcript = tmp_path / "t.jsonl"
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), *[None] * 6, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="enforce"))

    assert result.status == "completed"  # verdict unchanged either way
    assert samples["n"] > faults + 1  # the streak closed before the session ended
    failed = _lifecycle_events(adapter, "usage-sample-failed", task_id="b-1")
    recovered = _lifecycle_events(adapter, "usage-sample-recovered", task_id="b-1")
    if not faults:
        assert (failed, recovered) == ([], [])
        assert {hb["usage_sample_failures"] for hb in heartbeats} == {0}
        return
    (crumb,) = failed
    assert crumb["error"] == "OSError: unreadable 1"
    (crumb,) = recovered
    assert crumb["failures"] == faults
    # heartbeat N reports the streak as of sample N-1 (sampling follows the write)
    assert [hb["usage_sample_failures"] for hb in heartbeats][:6] == [0, 0, 1, 2, 3, 0]


def test_budget_nudge_send_failure_still_arms_grace(tmp_path, monkeypatch):
    """A dead/hung window can reject the wrap-up nudge (tmux send-keys
    raises); the trip must survive it and the grace still arm — the verdict
    then follows the normal paths (here: grace expiry under a live window)."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    def boom(handle, text):
        raise MultiplexerError("window gone")

    adapter.send_text = boom
    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=50.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5000
    # DW-449: the undelivered wrap-up nudge leaves a crumb naming it
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed", "b-1")
    assert failed["nudge"] == "budget"
    assert failed["error"] == "MultiplexerError: window gone"


def test_budget_notify_failure_does_not_break_trip(tmp_path, monkeypatch):
    """observe-degrade: an ATTENTION append failure (disk full, perms) degrades
    to a missing notification; the trip itself and the session proceed."""
    from bmad_loop import gates as gates_mod

    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gates_mod, "notify", boom)
    adapter.watcher = _ScriptedWatcher(
        [_start_event(transcript), None, _stop_event("b-1", "sess", str(transcript))],
        on_call=_advance_31(clock),
    )
    result = adapter.wait_for_completion(_budget_handle(), _budget_spec(tmp_path, mode="warn"))

    assert result.status == "completed"
    assert result.budget_weighted == 5000  # the trip proceeded past the failed notify
    tripped = [ln for ln in _lifecycle_lines(adapter, "b-1") if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1


def test_budget_grace_fires_on_wall_clock_when_monotonic_frozen(tmp_path, monkeypatch):
    """The #157 suspend signature on the budget grace: a host suspend freezes
    time.monotonic(), silently stretching the 'bounded' wrap-up window. The
    wall-clock co-bound expires it anyway."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)

    def advance(call_n):
        if call_n in (2, 3):
            clock["t"] += 31.0  # reach the sampling heartbeat: the trip arms the grace
        elif call_n >= 4:
            clock["wall"] += 31.0  # suspended host: wall counts on, monotonic frozen

    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=advance)
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=50.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5000
    assert sent == [generic.BUDGET_NUDGE_TEXT]


def test_budget_zero_grace_dead_window_takes_crash_path(tmp_path, monkeypatch):
    """A trip coinciding with window death must not discard a landed artifact
    just because grace is 0: the zero-grace exit re-probes liveness and routes
    a dead window through the crash path, which honors the artifact."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')

    alive_calls = {"n": 0}

    def flaky_alive(handle):
        alive_calls["n"] += 1
        return alive_calls["n"] == 1  # alive at the first idle-tick probe, dead at the trip

    adapter._window_alive = flaky_alive
    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=0.0)
    )

    assert result.status == "completed"  # crash path honored the artifact
    assert result.result_json == {"ok": True}
    assert result.budget_weighted == 5000
    assert sent == []


# ----------------------------------------------- post-kill reconcile (#61)
#
# A session that finished its work but lost its final Stop ends "stalled"
# (nudge-unresponsive under a live window), or "timeout" when no hook event
# ever arrived (total hook loss never arms the stall grace). Both verdicts
# discard the on-disk result — correctly, at verdict time, because the window
# was alive to distrust. run()'s finally-kill settles that question:
# _post_kill_reconcile re-probes and, on a provably dead window, re-runs the
# read-back and rescues a self-consistent successful terminal. These drive the
# hook in isolation, plus through run() for the kill-before-scan ordering.

_DONE_SPEC = (
    "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
    "## Auto Run Result\n\nStatus: done\nImplemented.\n"
)


def _unvouched(status="stalled", **extra) -> SessionResult:
    return SessionResult(status=status, session_id="sess", transcript_path="/t.jsonl", **extra)


def test_post_kill_reconcile_rescues_consistent_done_artifact(tmp_path):
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["post_kill_reconciled"] is True
    # the stall verdict's identity is preserved on the rescued result
    assert result.session_id == "sess"
    assert result.transcript_path == "/t.jsonl"


def test_post_kill_reconcile_rescues_timeout(tmp_path):
    """Total hook loss (misconfigured hooks, events-dir write failure) never arms
    the stall grace — the session exits `timeout` with no artifact check at all.
    The same post-kill rescue must cover it — upgrading the outcome, not the
    timing evidence: the fired-deadline stamps survive the rescue (#157)."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    original = _unvouched("timeout", timeout_fired_at=1234.5, timeout_expired_clock="wall")
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original)
    assert result.status == "completed"
    assert result.result_json["post_kill_reconciled"] is True
    assert result.timeout_fired_at == 1234.5
    assert result.timeout_expired_clock == "wall"


def test_post_kill_reconcile_rescues_over_budget(tmp_path):
    """over_budget joins the rescue set (#158): a terminal artifact the wrap-up
    nudge flushed at kill-time is honored once the window is provably dead —
    the tripped budget's sample survives the upgrade."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    original = _unvouched("over_budget", budget_weighted=5_000_000)
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original)
    assert result.status == "completed"
    assert result.result_json["post_kill_reconciled"] is True
    assert result.budget_weighted == 5_000_000


def test_post_kill_reconcile_leaves_other_statuses_alone(tmp_path):
    """completed and crashed already had their artifact read at verdict time;
    the hook must not touch them (nor re-scan for a completed result)."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    for status in ("completed", "crashed"):
        original = _unvouched(status)
        assert (
            adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original
        )
    # pins the base.py cross-claim that `session_vanished` rides only verdicts
    # this hook never rebuilds: if `crashed` ever joins the rescue set, this
    # rescuable artifact would produce a rebuilt result without the flag.
    vanished = _unvouched("crashed", session_vanished=True)
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), vanished) is vanished


def test_post_kill_reconcile_keeps_stall_when_window_alive_after_kill(tmp_path):
    """kill_window is best-effort; a window that survived it is still live, so the
    live-window invariant (#48/#53) still applies — no rescue."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: True
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    original = _unvouched()
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original)
    assert result is original
    assert result.status == "stalled"
    assert result.result_json is None


def test_post_kill_reconcile_probe_error_keeps_stall(tmp_path):
    """A transport failure on the post-kill probe means liveness is unknowable —
    and unknown is not dead (tri-state): never upgrade on a guess."""
    adapter, impl = make_dev_adapter(tmp_path)

    def boom(handle):
        raise MultiplexerError("tmux hang")

    adapter._window_alive = boom
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original
    # DW-453: the probe fault is crumbed with its error, then the abandoned
    # rescue names why it gave up.
    (probe,) = _lifecycle_events(adapter, "liveness-probe-failed")
    assert (probe["site"], probe["error"]) == ("post-kill", "MultiplexerError: tmux hang")
    (crumb,) = _lifecycle_events(adapter, "post-kill-rescue-abandoned")
    assert crumb["reason"] == "liveness-unknown"
    assert crumb["status"] == "stalled"
    assert "error" not in crumb  # the fault lives on the probe crumb
    assert [e["event"] for e in _lifecycle_lines(adapter)] == [
        "liveness-probe-failed",
        "post-kill-rescue-abandoned",
    ]


def test_post_kill_reconcile_alive_or_dead_window_writes_no_abandon_crumb(tmp_path):
    """The crumb marks only the two abandon arms: a window still alive after the
    kill (the live-window invariant) and a dead window that rescues both stay
    silent, so the crumb cannot be mistaken for "the reconcile ran"."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    adapter._window_alive = lambda handle: True
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original
    adapter._window_alive = lambda handle: False
    rescued = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())
    assert rescued.status == "completed"
    assert _lifecycle_events(adapter, "post-kill-rescue-abandoned") == []


def test_post_kill_reconcile_inconsistent_status_keeps_stall(tmp_path):
    """Frontmatter and prose actively disagreeing is exactly the low-trust state
    the stricter-than-crash gate exists for: keep the stall verdict."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: in-progress\n"
    )
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_blocked_artifact_keeps_stall(tmp_path):
    """A blocked terminal carries no finished work to preserve, and blocked-plus-
    nudge-unresponsive is weak evidence — not rescued."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: blocked\n---\n\n## Auto Run Result\n\nStatus: blocked\nStuck.\n"
    )
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_no_artifact_keeps_stall(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_rescues_aborted(tmp_path):
    """An operator's hard stop (#319) kills the window mid-wait, so a Stop event
    that had already landed is never read — the same lost-vouching problem
    `stalled` and `timeout` have, settled by the same trust model.

    The upgrade to `completed` does NOT resume the run: the engine re-reads the
    hard-stop file after saving the rescued session and stops there. So this
    rescue records the finished work *and* the stop is still honored — the pair
    is pinned engine-side by
    `test_engine.py::test_hard_stop_after_completed_session_stops_before_next_leg`.

    Ablation: drop `"aborted"` from the rescue tuple and the verdict stands
    unrescued.
    """
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched("aborted"))
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["post_kill_reconciled"] is True
    # the abort verdict's identity is preserved on the rescued result
    assert result.session_id == "sess"
    assert result.transcript_path == "/t.jsonl"


def test_post_kill_reconcile_ignores_pre_launch_artifact(tmp_path):
    """The launch floor still applies: a terminal spec predating this session is a
    stale prior artifact, not evidence this session finished."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_DONE_SPEC)
    handle = _dev_handle(launched_ns=spec_file.stat().st_mtime_ns + 1)
    original = _unvouched()
    assert adapter._post_kill_reconcile(handle, _dev_spec(tmp_path), original) is original


# ---- corrupt / unreadable artifacts: the rescue must never make things worse.
#
# The hook is the one path guaranteed to read a file immediately after run()'s
# finally-kill — precisely when a spec the CLI was mid-write is truncated, quite
# possibly through a multi-byte UTF-8 sequence. An escaping exception is NOT
# contained per-task: it unwinds past adapter.run() to the engine's broad
# `except Exception`, which marks the whole RUN crashed and abandons every
# remaining story. So a read fault keeps the original verdict, like every other
# keep-verdict branch.


def test_post_kill_reconcile_synth_read_error_keeps_stall(tmp_path, monkeypatch):
    """The load-bearing guard, pinned independently of devcontract's internals:
    whatever the read-back raises, the hook returns the verdict it was given.
    OSError and UnicodeDecodeError share no base class below Exception."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    for exc in (OSError("I/O error"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")):

        def raising(handle, spec, *, wait, dead_window=False, _exc=exc):
            raise _exc

        monkeypatch.setattr(adapter, "_synth_result", raising)
        original = _unvouched()
        assert (
            adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original
        )
    # DW-453: each abandon is crumbed with the fault that caused it
    crumbs = _lifecycle_events(adapter, "post-kill-rescue-abandoned")
    assert [(c["reason"], c["status"]) for c in crumbs] == [("unreadable-artifact", "stalled")] * 2
    assert crumbs[0]["error"] == "OSError: I/O error"
    assert crumbs[1]["error"].startswith("UnicodeDecodeError: ")


def test_post_kill_reconcile_non_utf8_scan_artifact_keeps_stall(tmp_path):
    """A truncated/binary `spec-*.md` on the mtime-scan path: find_result_artifact
    reads it to check for a terminal section, and its `except OSError` never
    catches a decode error."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_bytes(_BAD_UTF8)
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_non_utf8_fallback_marker_keeps_stall(tmp_path):
    """The no-spec fallback marker is matched by NAME, so the finder hands it back
    without ever reading it — the decode fault lands in synthesize_result instead.
    This is the artifact an injected-workflow session writes, and a `timeout`
    verdict reaches this hook having never read anything at all."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "bmad-dev-auto-result-3-1-dev-1.md").write_bytes(_BAD_UTF8)
    original = _unvouched("timeout")
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_non_utf8_stories_spec_keeps_stall(tmp_path):
    """Stories mode resolves the spec by id, not by scan; the same fault must
    degrade to a kept verdict there too."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    d = tmp_path / "epic" / "stories"
    d.mkdir(parents=True, exist_ok=True)
    (d / "1-slug.md").write_bytes(_BAD_UTF8)
    original = _unvouched()
    assert (
        adapter._post_kill_reconcile(_dev_handle(), _stories_spec(tmp_path), original) is original
    )


def test_stories_readback_oserror_spec_returns_none(tmp_path, monkeypatch):
    """The read-back *poll* (not the post-kill hook) is where the issue's headline
    crash lived: this path guards only UnicodeDecodeError, so an OSError escaped to
    engine.run()'s `except Exception` and marked the whole run crashed. It now reads
    like a spec that has not terminated yet — poll returns None, grace expires, the
    stall/timeout verdict routes through the designed ladder.

    `devcontract` binds `read_frontmatter` by ``from .verify import``, so patch the
    name on `devcontract`; patching `verify.read_frontmatter` would not rebind it.
    Faulting `Path.read_text` instead would also trip `stories.resolve_story_spec`,
    whose own guard would mask which read actually failed."""
    adapter, _ = make_dev_adapter(tmp_path)
    _write_story_spec(tmp_path, "1", "slug", _DONE_SPEC)

    def boom(_path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(generic.devcontract, "read_frontmatter", boom)
    assert adapter._stories_synth_result(_dev_handle(), _stories_spec(tmp_path), wait=False) is None


def test_post_kill_reconcile_blank_frontmatter_prose_done_rescues(tmp_path):
    """status_consistent is "no active disagreement": a blank frontmatter with prose
    `done` is exactly what a delivered Stop would have synthesized (the engine's
    reconcile repairs the lagging frontmatter downstream) — rescued."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text("## Auto Run Result\n\nStatus: done\nDone.\n")
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "done"


def test_post_kill_reconcile_present_but_blank_frontmatter_status_rescues(tmp_path):
    """Sibling of the test above at the shape that actually shipped broken: a
    frontmatter block IS present, with a blank `status:` line (YAML null) — the
    bmad-dev-auto template shape. The test above covers only fm={} (no block at
    all), and the two diverged: the no-block spec rescued while the template shape
    synthesized `status="none"`/`status_consistent=False` and was discarded as
    stalled, losing a session's finished work (#369)."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus:\nbaseline_revision: blankbase\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nDone.\n"
    )
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["baseline_commit"] == "blankbase"


def test_post_kill_reconcile_rescues_stories_spec(tmp_path):
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    _write_story_spec(
        tmp_path,
        "1",
        "foo",
        "---\nstatus: done\nbaseline_revision: story1base\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n",
    )
    result = adapter._post_kill_reconcile(_dev_handle(), _stories_spec(tmp_path), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["baseline_commit"] == "story1base"


def test_post_kill_reconcile_rescues_stories_plan_halt_leg(tmp_path):
    """The plan-halt leg's `ready-for-dev` is a successful terminal (marked
    plan_halt, no escalation) — a lost Stop on that leg is rescued too. This
    deliberately widens #61's literal done-only wording."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    _write_story_spec(tmp_path, "1", "foo", "---\nstatus: ready-for-dev\n---\n\nplan\n")
    spec = _stories_spec(tmp_path)
    spec.env["BMAD_LOOP_PLAN_HALT"] = "1"
    result = adapter._post_kill_reconcile(_dev_handle(), spec, _unvouched())
    assert result.status == "completed"
    assert result.result_json["plan_halt"] is True
    assert result.result_json["post_kill_reconciled"] is True


def test_run_kills_before_the_post_kill_probe(tmp_path):
    """run() must tear the window down before the hook probes/scans — the rescue's
    trust rests on the kill having settled liveness."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    order = []
    adapter.start_session = lambda spec: _dev_handle()
    adapter.wait_for_completion = lambda handle, spec: _unvouched()
    adapter.kill = lambda handle: order.append("kill")
    adapter._window_alive = lambda handle: (order.append("probe"), False)[1]
    result = adapter.run(_dev_spec(tmp_path))
    assert order == ["kill", "probe"]
    assert result.status == "completed"


def test_run_exception_kills_without_reconcile(tmp_path):
    """A raising wait_for_completion (e.g. RunStopped) must still kill the window
    and propagate — the hook only runs on the normal return path."""
    adapter, _ = make_dev_adapter(tmp_path)
    calls = []
    adapter.start_session = lambda spec: _dev_handle()

    def raising_wait(handle, spec):
        raise RuntimeError("stop requested")

    adapter.wait_for_completion = raising_wait
    adapter.kill = lambda handle: calls.append("kill")
    adapter._post_kill_reconcile = lambda handle, spec, result: calls.append("hook")
    with pytest.raises(RuntimeError, match="stop requested"):
        adapter.run(_dev_spec(tmp_path))
    assert calls == ["kill"]


# ----------------------------------- env-fault classification (#194, part 1/3)
#
# A coding CLI that loses its API connection idles out the session clock and is
# stamped `timeout` (or `stalled`/`crashed`), indistinguishable from a real
# wall-clock timeout. _classify_env_fault reads the tee'd pane log's tail ONCE
# after the verdict and reconcile settle, matches the profile's env_fault_patterns
# against the ANSI-stripped lines, and stamps env_fault/env_fault_evidence so a
# later phase can PAUSE instead of charging a dev attempt. These pin the classifier
# in isolation plus its ordering through run(). Downstream consumption is phase 2+.

_ENV_FAULT_TASK = "1-1-a-dev-1"


def _write_task_log(adapter, data: bytes, task_id=_ENV_FAULT_TASK) -> None:
    (adapter.logs_dir / f"{task_id}.log").write_bytes(data)


def _classify(adapter, status, *, result_json=None, task_id=_ENV_FAULT_TASK) -> SessionResult:
    handle = SessionHandle(task_id=task_id, native_id="@1")
    result = SessionResult(status=status, result_json=result_json)
    spec = make_spec(adapter.run_dir, task_id=task_id)
    return adapter._classify_env_fault(handle, spec, result)


def test_classify_env_fault_flags_timeout_from_ansi_log(tmp_path):
    """The headline case: a timeout whose pane log holds an ANSI-colored
    `API Error … Unable to connect to API (ConnectionRefused)` line is stamped
    env_fault, the evidence is the ANSI-stripped line, and an
    `env-fault-classified` breadcrumb is written."""
    adapter = make_adapter(tmp_path)  # claude profile ships the seed pattern
    _write_task_log(
        adapter,
        b"building the diff...\n"
        b"\x1b[31mAPI Error: Unable to connect to API (ConnectionRefused)\x1b[0m\n"
        b"idle...\n",
    )
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.status == "timeout"  # the status string is unchanged
    assert result.env_fault_evidence == "API Error: Unable to connect to API (ConnectionRefused)"
    assert "\x1b" not in result.env_fault_evidence  # ANSI stripped
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-classified"]
    assert events[0]["status"] == "timeout"
    assert "ConnectionRefused" in events[0]["evidence"]


@pytest.mark.parametrize("status", ["stalled", "crashed"])
def test_classify_env_fault_flags_stalled_and_crashed(tmp_path, status):
    """stalled and crashed join timeout in the eligible set — all three can be a
    lost-connection session dressed up as a non-completed verdict."""
    adapter = make_adapter(tmp_path)
    _write_task_log(adapter, b"API Error: Connection closed mid-response\n")
    result = _classify(adapter, status)
    assert result.env_fault is True
    assert result.env_fault_evidence == "API Error: Connection closed mid-response"


def test_classify_env_fault_ignores_completed_and_over_budget(tmp_path):
    """completed never reaches the scan (it carries result_json), and over_budget is
    excluded outright — a budget crossing proves real API traffic. Both pass through
    unchanged (same object), with no breadcrumb."""
    adapter = make_adapter(tmp_path)
    _write_task_log(adapter, b"API Error: Connection closed mid-response\n")
    completed = _classify(adapter, "completed", result_json={"ok": True})
    assert completed.env_fault is False and completed.env_fault_evidence is None
    over = _classify(adapter, "over_budget")
    assert over.env_fault is False and over.env_fault_evidence is None
    assert _lifecycle_lines(adapter, _ENV_FAULT_TASK) == []


def test_classify_env_fault_ignores_result_json_present(tmp_path):
    """The guard is `result_json is None`: an eligible status that somehow carries a
    result dict is trusted work, never re-classified."""
    adapter = make_adapter(tmp_path)
    _write_task_log(adapter, b"API Error: Connection closed mid-response\n")
    result = _classify(adapter, "timeout", result_json={"salvaged": True})
    assert result.env_fault is False
    assert _lifecycle_lines(adapter, _ENV_FAULT_TASK) == []


def test_classify_env_fault_inert_without_patterns(tmp_path):
    """A profile with no env_fault_patterns never classifies, even with a matching
    line in the log — so mixing EnvFaultMixin into an adapter is always safe.

    Builds the empty profile explicitly rather than borrowing whichever shipped CLI
    happens to have none (it used to borrow codex). Four profiles are in fact
    unseeded — see test_unseeded_profiles_stay_inert — but which ones is a shipping
    decision that has changed once already and should not be able to silently
    invalidate this test.

    The profile is swapped BEFORE the first classification on purpose:
    _env_fault_patterns is a cached_property, so a swap afterwards would leave the
    old patterns compiled (documented on the property)."""
    adapter = make_adapter(tmp_path)
    # The tail scan also covers both usage-limit lists (#610), which claude
    # seeds, so all three are emptied for the scan to be inert.
    adapter.profile = dataclasses.replace(
        adapter.profile, env_fault_patterns=(), usage_limit_patterns=(), usage_wait_patterns=()
    )
    assert adapter._tail_scan_patterns == ()
    _write_task_log(adapter, b"API Error: Connection closed mid-response\n")
    # DW-373: an empty pattern set matches nothing anyway, so the verdict alone
    # cannot tell the guard from a full scan. Pin the guard itself: the log is
    # never even located. ABLATION: drop `if not self._tail_scan_patterns` from
    # `_classify_env_fault` and `opened` records the task.
    opened: list[str] = []
    real_log_paths = adapter._env_fault_log_paths

    def recording_log_paths(task_id: str):
        opened.append(task_id)
        return real_log_paths(task_id)

    adapter._env_fault_log_paths = recording_log_paths
    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert _lifecycle_lines(adapter, _ENV_FAULT_TASK) == []
    assert opened == []


def test_classify_env_fault_no_match_leaves_verdict(tmp_path):
    """A log with no transport-failure line (only benign output that mentions
    `API Error` in prose, the false-positive control) leaves the verdict alone."""
    adapter = make_adapter(tmp_path)
    _write_task_log(adapter, b"the story tests how we surface an API Error to users\n")
    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert _lifecycle_lines(adapter, _ENV_FAULT_TASK) == []


def test_classify_env_fault_missing_log_declines_with_a_crumb(tmp_path):
    """No pane log at all (an OSError on read) → no classification, no crash —
    the best-effort doctrine — but no longer silently (DW-460): the scan never
    looked, so an outage in that log would read as an ordinary failure. An
    `env-fault-scan-failed` crumb names the stage, the log and the error.
    ABLATION: drop the crumb in the OSError arm and the event list is empty."""
    adapter = make_adapter(tmp_path)  # no log file written
    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_evidence is None
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-scan-failed"]
    assert events[0]["stage"] == "read"
    assert events[0]["log"] == str(adapter.logs_dir / f"{_ENV_FAULT_TASK}.log")
    assert events[0]["error"].startswith("FileNotFoundError: ")


def test_classify_env_fault_unreadable_log_declines_with_a_crumb(tmp_path):
    """Not only absence: any OSError on the tail read (here the log path is a
    directory) declines the same way and crumbs its own error (DW-460)."""
    adapter = make_adapter(tmp_path)
    (adapter.logs_dir / f"{_ENV_FAULT_TASK}.log").mkdir()
    result = _classify(adapter, "timeout")
    assert result.env_fault is False and result.env_fault_evidence is None
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-scan-failed"]
    assert events[0]["stage"] == "read"
    assert events[0]["error"].split(":")[0] in {"IsADirectoryError", "PermissionError"}


def test_classify_env_fault_last_match_wins_and_truncates(tmp_path):
    """Multiple matching lines → the LAST one is the evidence (the most recent
    failure), and a long line is truncated to ENV_FAULT_EVIDENCE_MAX."""
    adapter = make_adapter(tmp_path)
    filler = "x" * 400
    _write_task_log(
        adapter,
        (
            f"API Error: Connection closed mid-response FIRST {filler}\n"
            f"unrelated line\n"
            f"API Error: Connection closed mid-response LAST {filler}\n"
        ).encode(),
    )
    result = _classify(adapter, "crashed")
    assert result.env_fault is True
    assert len(result.env_fault_evidence) == generic.ENV_FAULT_EVIDENCE_MAX
    assert "LAST" in result.env_fault_evidence  # last match won
    assert "FIRST" not in result.env_fault_evidence


def test_run_classifies_env_fault_after_reconcile(tmp_path):
    """Through run(): a non-rescued timeout (window still alive at the post-kill
    probe) whose log tail matches is stamped env_fault — classification runs on the
    reconcile-settled result."""
    adapter, _impl = make_dev_adapter(tmp_path)
    _write_task_log(
        adapter,
        b"\x1b[31mAPI Error: Unable to connect to API (ECONNREFUSED)\x1b[0m\n",
        task_id="3-1-dev-1",
    )
    adapter.start_session = lambda spec: _dev_handle()
    adapter.wait_for_completion = lambda handle, spec: _unvouched("timeout")
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: True  # alive → reconcile keeps the timeout
    result = adapter.run(_dev_spec(tmp_path))
    assert result.status == "timeout"
    assert result.env_fault is True
    assert "ECONNREFUSED" in result.env_fault_evidence


# A pattern match is overruled by a tracked nonzero usage read (#764): a late
# transient provider 5xx in the tail of a session that billed tokens is a real
# timeout, so it is charged and retried instead of pausing the run. Untracked,
# zero, or a usage-read fault keeps the #194 verdict.

_OVERLOADED = b"API Error: 529 Overloaded\n"


def test_classify_env_fault_overruled_by_tracked_nonzero_usage(tmp_path):
    """The #764 headline: the claude 529 line plus measured usage leaves env_fault
    False, keeps the matched line on env_fault_overruled, and swaps the
    classified breadcrumb for an `env-fault-overruled` one carrying the tokens.
    ABLATION: drop the veto branch and env_fault comes back True."""
    adapter = make_adapter(tmp_path)
    adapter.read_usage = lambda r: TokenUsage(input_tokens=5)
    _write_task_log(adapter, b"implementing...\n" + _OVERLOADED)
    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_evidence is None
    assert result.env_fault_overruled == "API Error: 529 Overloaded"
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-overruled"]
    assert events[0]["tokens"] == 5
    assert events[0]["status"] == "timeout"
    assert events[0]["evidence"] == "API Error: 529 Overloaded"


def _assert_env_fault_kept(adapter, usage) -> None:
    adapter.read_usage = lambda r: usage
    _write_task_log(adapter, _OVERLOADED)
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.env_fault_evidence == "API Error: 529 Overloaded"
    assert result.env_fault_overruled is None
    assert [e["event"] for e in _lifecycle_lines(adapter, _ENV_FAULT_TASK)] == [
        "env-fault-classified"
    ]


def test_classify_env_fault_kept_on_tracked_zero_usage(tmp_path):
    """Tracked zero usage is no work measured: the #194 verdict stands, so a
    persistent outage still pauses."""
    _assert_env_fault_kept(make_adapter(tmp_path), TokenUsage())


def test_classify_env_fault_kept_on_untracked_usage(tmp_path):
    """Untracked usage (None) is no measurement at all: only a measurement
    overrules, so the #194 verdict stands."""
    _assert_env_fault_kept(make_adapter(tmp_path), None)


@pytest.mark.parametrize(
    "exc", [OSError("transcript gone"), ValueError("bad jsonl: SECRET-PROMPT-TEXT")]
)
def test_classify_env_fault_kept_when_usage_read_raises(tmp_path, exc):
    """A usage-read fault never escapes and keeps the verdict, but it is not
    silent: an `env-fault-usage-read-failed` crumb ahead of the classified one
    tells the post-mortem the veto never measured (a transient fault the
    engine's own read no longer sees would otherwise leave no trace). The crumb
    names the exception class only — a parser's message can quote transcript
    content, which must not reach the journal.
    ABLATION: drop the crumb and the event list loses its first entry; journal
    the message and the `error` equality fails."""
    adapter = make_adapter(tmp_path)

    def raising(_result):
        raise exc

    adapter.read_usage = raising
    _write_task_log(adapter, _OVERLOADED)
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.env_fault_overruled is None
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == [
        "env-fault-usage-read-failed",
        "env-fault-classified",
    ]
    assert events[0]["error"] == type(exc).__name__


def test_classify_env_fault_no_usage_read_without_pattern_hit(tmp_path):
    """Usage is read only after a pattern hit: a healthy log costs no read, so
    the no-overrule path stays byte-identical."""
    adapter = make_adapter(tmp_path)
    reads: list[SessionResult] = []
    adapter.read_usage = lambda r: (reads.append(r), TokenUsage(input_tokens=5))[1]
    _write_task_log(adapter, b"all tests pass\n")
    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_overruled is None
    assert reads == []
    assert _lifecycle_lines(adapter, _ENV_FAULT_TASK) == []


# The #610 captured Claude Code usage-limit lines, verbatim (this file is a
# DELIBERATE_CORPUS_FILES entry: its fixtures must be lines the shipped patterns
# really match). Credit exhaustion BLOCKS (usage_limit_patterns); the
# session-window limit WAITS for its reset (usage_wait_patterns).
USAGE_CREDITS_LINE = (
    "⎿ You're out of usage credits. Run /usage-credits to keep using Fable 5.1 "
    "or /model to switch models."
)
USAGE_SESSION_LINE = "⎿  You've hit your session limit · resets 7:20pm"


def _usage_evidence(adapter, line=USAGE_CREDITS_LINE) -> str:
    """The `usage_limited` string the live pane gate writes for `line`."""
    return f"pane matched {adapter.profile.usage_limit_patterns[0]!r}: {line.strip()}"


@pytest.mark.parametrize("status", ["timeout", "stalled"])
def test_usage_limited_env_fault_is_not_overruled_by_tokens(tmp_path, status):
    """A LIVE usage-limit sighting (`usage_limited`, #610) is the one env-fault
    verdict the #764 token veto does not touch: tracked nonzero usage leaves
    env_fault True with the pane evidence, usage is never read, the log tail is
    never scanned (its own usage line would be overruled), and the classified
    crumb says `usage_limited=True`.
    ABLATION: drop the `if result.usage_limited is not None:` short-cut and the
    tail match is overruled (env_fault False)."""
    adapter = make_adapter(tmp_path)
    reads: list[SessionResult] = []
    adapter.read_usage = lambda r: (reads.append(r), TokenUsage(input_tokens=5))[1]
    _write_task_log(adapter, f"implementing...\n{USAGE_CREDITS_LINE}\n".encode())
    evidence = _usage_evidence(adapter)
    handle = SessionHandle(task_id=_ENV_FAULT_TASK, native_id="@1")
    live = SessionResult(
        status=status,
        parked=True,
        parked_evidence=evidence,
        usage_limited=evidence,
        usage_limit_class=USAGE_LIMIT_BLOCKED,
    )
    spec = make_spec(adapter.run_dir, task_id=_ENV_FAULT_TASK)
    result = adapter._classify_env_fault(handle, spec, live)
    assert result.env_fault is True
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED  # the live class survives
    assert result.env_fault_evidence == evidence
    assert result.env_fault_overruled is None
    assert reads == []
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-classified"]
    assert events[0]["usage_limited"] is True
    assert events[0]["evidence"] == evidence
    assert events[0]["status"] == status


def test_tail_only_usage_match_is_still_overruled(tmp_path):
    """The usage lists also scan the log TAIL as ordinary families (#610), and
    there the #764 veto applies: a limit line the pane no longer showed, from a
    session that billed tokens, is overruled like any other match. The untracked
    twin pins that the tail scan really reaches the usage lists (else both
    halves would read False for a scan that never matched)."""
    log = f"implementing...\n{USAGE_CREDITS_LINE}\nback to work\n".encode()
    tracked = make_adapter(tmp_path)
    tracked.read_usage = lambda r: TokenUsage(input_tokens=5)
    _write_task_log(tracked, log)
    result = _classify(tracked, "timeout")
    assert result.usage_limited is None
    assert result.env_fault is False
    assert result.env_fault_overruled is not None
    assert "Run /usage-credits" in result.env_fault_overruled
    assert [e["event"] for e in _lifecycle_lines(tracked, _ENV_FAULT_TASK)] == [
        "env-fault-overruled"
    ]

    untracked = make_adapter(tmp_path)
    untracked.read_usage = lambda r: None
    _write_task_log(untracked, log)
    kept = _classify(untracked, "timeout")
    assert kept.env_fault is True
    assert "Run /usage-credits" in kept.env_fault_evidence
    assert kept.usage_limited is None  # the tail never sets the live field
    assert kept.usage_limit_class is None  # ...nor its class (DW-591)


def test_run_overruled_timeout_is_plain_timeout(tmp_path):
    """Through run(): an overruled timeout stays a plain timeout, and the
    zero-token classifier does not read usage a second time.
    ABLATION: drop the veto branch and env_fault comes back True."""
    adapter, _impl = make_dev_adapter(tmp_path)
    _write_task_log(adapter, b"implementing...\n" + _OVERLOADED, task_id="3-1-dev-1")
    reads: list[SessionResult] = []
    adapter.read_usage = lambda r: (reads.append(r), TokenUsage(output_tokens=7))[1]
    adapter.start_session = lambda spec: _dev_handle()
    adapter.wait_for_completion = lambda handle, spec: _unvouched("timeout")
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: True  # alive → reconcile keeps the timeout
    result = adapter.run(_dev_spec(tmp_path))
    assert result.status == "timeout"
    assert result.env_fault is False
    assert result.env_fault_evidence is None
    assert result.env_fault_overruled == "API Error: 529 Overloaded"
    assert len(reads) == 1  # the classifier's read only


def _run_timeout_over_transcript(tmp_path, entries) -> SessionResult:
    """Drive the production dev adapter's run() to a non-rescued timeout whose
    transcript is a real claude-jsonl file holding `entries` (no task log, so
    the EnvFaultMixin pattern hook finds nothing)."""
    adapter, _impl = make_dev_adapter(tmp_path)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    adapter.start_session = lambda spec: _dev_handle()
    adapter.wait_for_completion = lambda handle, spec: SessionResult(
        status="timeout", session_id="sess", transcript_path=str(transcript)
    )
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: True  # alive → reconcile keeps the timeout
    return adapter.run(_dev_spec(tmp_path))


def test_run_classifies_zero_token_timeout_on_production_adapter(tmp_path):
    """DW-364 through the real adapter's run(), whose `_classify_env_fault` is
    EnvFaultMixin's (no super): a timeout whose transcript holds only Claude
    Code's synthetic API-error entry (tracked, all-zero usage) is an env fault.
    ABLATION: moving the zero-token step into the base `_classify_env_fault`
    hook leaves this False."""
    synthetic_error = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {
            "model": "<synthetic>",
            "role": "assistant",
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    }
    result = _run_timeout_over_transcript(tmp_path, [synthetic_error])
    assert result.status == "timeout"
    assert result.env_fault is True
    assert result.env_fault_evidence == ZERO_TOKEN_TIMEOUT_EVIDENCE


def test_run_does_not_classify_untracked_timeout_on_production_adapter(tmp_path):
    """DW-364 guard pin: a transcript with no usage block is untracked, not free."""
    user_line = {"type": "user", "message": {"role": "user", "content": "go"}}
    result = _run_timeout_over_transcript(tmp_path, [user_line])
    assert result.status == "timeout"
    assert result.env_fault is False


def test_run_reconcile_upgrade_is_not_reclassified(tmp_path):
    """The ordering invariant: a session reconcile upgrades to completed is NOT
    re-classified, even though the same log tail would match — env_fault runs after
    the reconcile and only ever inspects a non-completed, result-less verdict."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)  # a done artifact to rescue
    _write_task_log(
        adapter,
        # Padded past PROOF_OF_WORK_MIN_LOG_BYTES: this fixture stands in for a
        # session that implemented the story and then lost its Stop, and such a
        # session renders. A log holding ONLY the error line would be a session that
        # rendered ~50 bytes total, which the #261 gate correctly declines to rescue
        # — it would make this ordering test depend on a scenario it is not about.
        b"working...\n" * 32 + b"API Error: Unable to connect to API (ECONNREFUSED)\n",
        task_id="3-1-dev-1",
    )
    adapter.start_session = lambda spec: _dev_handle()
    adapter.wait_for_completion = lambda handle, spec: _unvouched("timeout")
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: False  # dead → reconcile rescues to completed
    result = adapter.run(_dev_spec(tmp_path))
    assert result.status == "completed"
    assert result.env_fault is False
    assert result.env_fault_evidence is None


class _StartSessionMux:
    """Minimal mux to drive the real start_session: new_window returns a stable id
    and pipe_pane records the log path it was handed (it writes nothing itself)."""

    def __init__(self):
        self.piped: list[tuple[str, Path]] = []
        self.windows: list[tuple[str, str, Path]] = []

    def new_window(self, session_name, window_name, cwd, env, cmd):
        self.windows.append((session_name, window_name, Path(cwd)))
        return "@1"

    def pipe_pane(self, window_id, log_file):
        self.piped.append((window_id, Path(log_file)))

    def has_session(self, name):
        # The crash-path diagnosis probe (#489) asks this; these tests are about a
        # window that died under a session that is still very much there.
        return True

    def has_registry_namespace(self):
        # tmux-shaped: the shared-registry ownership gate (#729) stays out.
        return False


@pytest.mark.parametrize(
    "task_id_kind", ["absolute", "parent-traversal", "empty", "windows-reserved"]
)
def test_start_session_refuses_unconfined_task_id_without_side_effects(tmp_path, task_id_kind):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (outside / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    task_ids = {
        "absolute": str(outside),
        "parent-traversal": str(Path("..") / ".." / "outside"),
        "empty": "",
        "windows-reserved": "CON",
    }
    task_id = task_ids[task_id_kind]
    escaped_log = adapter.logs_dir / f"{task_id}.log"

    with pytest.raises(AdapterTaskDirectoryError, match="expected one clean path segment"):
        adapter.start_session(make_spec(tmp_path, task_id=task_id))

    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.tasks_dir.iterdir()) == []
    assert list(adapter.logs_dir.iterdir()) == []
    assert not escaped_log.exists()
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_run_raises_when_new_window_creates_no_window(tmp_path, monkeypatch):
    """A tmux-family new-window that exits 0 and prints no window id (psmux with
    a `-`-leading `-n` value, #1061) raises out of adapter.run, before any pane
    pin or pipe-pane, instead of handing the engine "" to watch as a crashed
    session. The engine's handling of that raise is pinned in test_engine
    (test_window_launch_failure_crashes_the_run_instead_of_a_no_work_pause).

    Ablation (performed): drop tmux_base's _require_window_id call and run()
    goes on to pin and pipe window "" instead of raising."""
    verbs: list[str] = []

    def fake(argv, **_k):
        verbs.append(argv[2])
        out = "0\n" if argv[2] == "display-message" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    adapter = make_adapter(tmp_path, mux=TmuxMultiplexer())
    adapter._ensure_session = lambda: None
    spec = make_spec(tmp_path, task_id="3-2-aaaaaa-a-bbbbbbbbb-c-dd-eeeeeee-ff-ggggggg-dev-1")

    with pytest.raises(tmux_base.TmuxError, match="exited 0 but printed no window id"):
        adapter.run(spec)

    assert verbs == ["display-message", "new-window"]


def test_start_session_refuses_symlinked_task_directory_without_side_effects(tmp_path):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (outside / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    try:
        task_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    with pytest.raises(AdapterTaskDirectoryError, match="symlink or junction"):
        adapter.start_session(make_spec(tmp_path, task_id=task_id))

    assert task_dir.is_symlink()
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_start_session_refuses_symlinked_tasks_root_without_side_effects(tmp_path):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    adapter.tasks_dir.rmdir()
    try:
        adapter.tasks_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    with pytest.raises(AdapterTaskDirectoryError, match="tasks directory is a symlink"):
        adapter.start_session(make_spec(tmp_path, task_id="clean-task"))

    assert adapter.tasks_dir.is_symlink()
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_start_session_refuses_junction_like_tasks_root_before_mutation(tmp_path, monkeypatch):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    monkeypatch.setattr(adapter_base, "is_link_like", lambda path: Path(path) == adapter.tasks_dir)

    with pytest.raises(AdapterTaskDirectoryError, match="tasks directory is a symlink"):
        adapter.start_session(make_spec(tmp_path, task_id="clean-task"))

    assert list(adapter.tasks_dir.iterdir()) == []
    assert list(adapter.logs_dir.iterdir()) == []
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_start_session_replaces_prompt_symlink_without_following_it(tmp_path):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._ensure_session = lambda: None
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    outside_prompt = tmp_path / "outside-prompt.txt"
    outside_prompt.write_text("theirs", encoding="utf-8")
    prompt_path = task_dir / "prompt.txt"
    try:
        prompt_path.symlink_to(outside_prompt)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")
    spec = make_spec(tmp_path, task_id=task_id)

    adapter.start_session(spec)

    assert outside_prompt.read_text(encoding="utf-8") == "theirs"
    assert not prompt_path.is_symlink()
    assert prompt_path.read_text(encoding="utf-8") == spec.prompt + "\n"
    assert len(mux.windows) == 1
    assert len(mux.piped) == 1


def test_start_session_replaces_prompt_hardlink_without_following_it(tmp_path):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._ensure_session = lambda: None
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    outside_prompt = tmp_path / "outside-prompt.txt"
    outside_prompt.write_text("theirs", encoding="utf-8")
    prompt_path = task_dir / "prompt.txt"
    try:
        os.link(outside_prompt, prompt_path)
    except OSError as exc:
        pytest.skip(f"hardlinks unavailable: {exc}")
    spec = make_spec(tmp_path, task_id=task_id)

    adapter.start_session(spec)

    assert outside_prompt.read_text(encoding="utf-8") == "theirs"
    assert prompt_path.stat().st_ino != outside_prompt.stat().st_ino
    assert prompt_path.read_text(encoding="utf-8") == spec.prompt + "\n"


def test_start_session_preserves_existing_regular_prompt_inode(tmp_path):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._ensure_session = lambda: None
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    prompt_path = task_dir / "prompt.txt"
    prompt_path.write_text("old", encoding="utf-8")
    inode = prompt_path.stat().st_ino
    spec = make_spec(tmp_path, task_id=task_id)

    adapter.start_session(spec)

    assert prompt_path.stat().st_ino == inode
    assert prompt_path.read_text(encoding="utf-8") == spec.prompt + "\n"


class _FreshSessionMux(_StartSessionMux):
    """No session yet: start_session mints one; records the cwd it is minted at."""

    def __init__(self):
        super().__init__()
        self.sessions: list[tuple[str, Path]] = []

    def has_session(self, name):
        return any(n == name for n, _ in self.sessions)

    def new_session(self, name, cwd, cols=None, lines=None):
        self.sessions.append((name, Path(cwd)))

    def set_session_option(self, name, key, value):
        pass


def test_start_session_mints_the_session_at_the_project_root_not_the_unit_cwd(tmp_path):
    """#902: the session's server and initial window keep the cwd it is minted
    at for the whole run, so minting it in the first unit's worktree pins that
    worktree (Windows then refuses to remove it). The session goes to the
    project root; the window still opens in the unit's own cwd."""
    project = tmp_path
    run_dir = project / ".bmad-loop" / "runs" / "RID"
    worktree = run_dir / "worktrees" / "1"
    worktree.mkdir(parents=True)
    mux = _FreshSessionMux()
    adapter = GenericTmuxAdapter(
        run_dir=run_dir,
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        mux=mux,
    )

    adapter.start_session(make_spec(worktree, task_id="1-dev"))
    adapter.start_session(make_spec(worktree, task_id="1-review"))

    assert mux.sessions == [(adapter.session_name, project)]
    assert [cwd for _, _, cwd in mux.windows] == [worktree, worktree]


@pytest.mark.parametrize(
    "artifact_name",
    ["heartbeat.json", "resultless-stops.jsonl", "session-lifecycle.jsonl"],
)
def test_start_session_refuses_redirected_task_artifact_before_mutation(tmp_path, artifact_name):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    task_dir = adapter.tasks_dir / "clean-task"
    task_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("theirs", encoding="utf-8")
    try:
        (task_dir / artifact_name).symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")

    with pytest.raises(AdapterTaskDirectoryError, match="artifact is a symlink"):
        adapter.start_session(make_spec(tmp_path, task_id="clean-task"))

    assert outside.read_text(encoding="utf-8") == "theirs"
    assert not (task_dir / "prompt.txt").exists()
    assert list(adapter.logs_dir.iterdir()) == []
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


@pytest.mark.parametrize("redirect_kind", ["root", "junction-like-root", "log-file"])
def test_start_session_refuses_redirected_log_path_before_mutation(
    tmp_path, redirect_kind, monkeypatch
):
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "theirs.log"
    outside_file.write_text("theirs", encoding="utf-8")
    try:
        if redirect_kind == "root":
            adapter.logs_dir.rmdir()
            adapter.logs_dir.symlink_to(outside, target_is_directory=True)
        elif redirect_kind == "junction-like-root":
            monkeypatch.setattr(
                adapter_base,
                "is_link_like",
                lambda path: Path(path) == adapter.logs_dir,
            )
        else:
            (adapter.logs_dir / "clean-task.log").symlink_to(outside_file)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises(AdapterTaskDirectoryError, match="artifact (directory )?is a symlink"):
        adapter.start_session(make_spec(tmp_path, task_id="clean-task"))

    assert outside_file.read_text(encoding="utf-8") == "theirs"
    assert not (adapter.tasks_dir / "clean-task").exists()
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_start_session_refuses_junction_like_task_directory_before_mutation(tmp_path, monkeypatch):
    """The adapter consumes the shared predicate's Windows-junction verdict.

    platform_util's reparse-tag tests own junction detection itself; an ordinary
    directory standing in here makes this composition arm run on every platform.
    """
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    ensure_calls = []
    adapter._ensure_session = lambda: ensure_calls.append(True)
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    (task_dir / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (task_dir / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in task_dir.iterdir()}
    monkeypatch.setattr(adapter_base, "is_link_like", lambda path: Path(path) == task_dir)

    with pytest.raises(AdapterTaskDirectoryError, match="symlink or junction"):
        adapter.start_session(make_spec(tmp_path, task_id=task_id))

    assert {path.name: path.read_bytes() for path in task_dir.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert ensure_calls == []
    assert mux.windows == []
    assert mux.piped == []


def test_validated_task_directory_refuses_direct_junction_verdict(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "clean-task"
    monkeypatch.setattr(adapter_base, "is_link_like", lambda path: Path(path) == task_dir)

    with pytest.raises(AdapterTaskDirectoryError, match="task directory is a symlink"):
        adapter_base.validated_task_directory(tasks_dir, "clean-task")


def test_start_session_resets_reused_task_log(tmp_path):
    """A re-armed run reuses task_ids and both mux backends APPEND to
    logs/<task_id>.log, so a prior cycle's transport-failure line would linger in the
    64 KiB tail and mis-flag a later unrelated timeout. start_session drops the stale
    tee before re-piping (mirroring the result.json unlink), so the reused path holds
    only the current session's output.

    It then re-creates the file EMPTY rather than leaving it absent, so a window that
    dies before pipe_pane attaches still reports "rendered nothing" to the #261
    proof-of-work gate instead of "no pane signal here" (#298 review). The invariant
    this pins is that no stale BYTE survives — not that no file does."""
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._ensure_session = lambda: None  # skip the tmux server plumbing
    task_id = _ENV_FAULT_TASK
    _write_task_log(
        adapter, b"API Error: Unable to connect to API (ECONNREFUSED)\n", task_id=task_id
    )
    log_path = adapter.logs_dir / f"{task_id}.log"
    assert log_path.stat().st_size > 0  # the prior cycle's tee is present...

    adapter.start_session(make_spec(tmp_path, task_id=task_id))

    # ...and start_session dropped every stale byte before re-piping, leaving the
    # empty file the proof-of-work gate needs to read a dead-on-arrival window.
    assert log_path.read_bytes() == b""
    assert mux.piped == [("@1", log_path)]  # the fresh tee attaches to the same path
    # a re-driven session that times out with no NEW matching output is not misclassified
    assert _classify(adapter, "timeout", task_id=task_id).env_fault is False


def test_start_session_drops_every_reused_task_cycle_artifact(tmp_path):
    """A re-armed run reuses task_ids, so anything a prior cycle left in
    tasks/<task_id>/ is handed to whatever session lands on the id next — and
    `resolve._gather_escalations` reads those files back to decide what to show the
    operator. An ABSENT file must still start cleanly (missing_ok).

    Iterates `journal.TASK_CYCLE_ARTIFACTS` rather than naming the files, so this
    covers the list rather than today's two entries: a third artifact added to the
    constant is asserted here with no edit. The parity with
    `OpencodeHTTPAdapter.start_session` used to be a claim in a docstring — both
    adapters now loop over the same constant, and
    `test_portability_guard.test_task_cycle_artifacts_named_only_through_the_constant`
    refuses a bare literal that would let one drift from the other."""
    mux = _StartSessionMux()
    adapter = make_adapter(tmp_path, mux=mux)
    adapter._ensure_session = lambda: None  # skip the tmux server plumbing
    task_id = _ENV_FAULT_TASK
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    assert TASK_CYCLE_ARTIFACTS, "the constant is the list under test; an empty one is vacuous"
    stale = [task_dir / name for name in TASK_CYCLE_ARTIFACTS]
    for path in stale:
        path.write_text(
            json.dumps({"escalations": [{"severity": "CRITICAL", "detail": "last cycle"}]}),
            encoding="utf-8",
        )

    adapter.start_session(make_spec(tmp_path, task_id=task_id))
    assert [p for p in stale if p.exists()] == []

    # ...and with the files already gone the unlinks are no-ops, not errors. What this
    # second call asserts is that it RETURNS (the missing_ok path); re-asserting their
    # absence would only restate the line above, since nothing re-created them.
    assert adapter.start_session(make_spec(tmp_path, task_id=task_id)) is not None


def test_classify_env_fault_bounds_pathological_pattern(tmp_path, monkeypatch):
    """A pathological operator regex can't hang run() teardown: each match is bounded
    by ENV_FAULT_MATCH_TIMEOUT_S, and exceeding it aborts the WHOLE scan and declines
    to classify (best-effort, like an unreadable log) rather than backtracking forever
    on a long tail line.

    Two details keep this test honest, and it was vacuous without both:

    * The patch targets ``env_fault``, the module that DEFINES the constant and reads
      it at ``pat.search`` time. Patching ``generic`` — which only re-exports the name,
      copying the object binding — never reaches the classifier, so the scan silently
      ran at the 2.0s default.
    * The second, trivially-matching pattern is what makes "declined because a match
      timed out" distinguishable from "found nothing". With a lone non-matching
      backtracker, ``evidence is None`` holds for BOTH reasons, so the assertions
      passed with the timeout gate deleted outright. Here, any scan that is not cut
      short reaches ``!$``, matches, and reddens every assertion below — which is
      also what catches the patch being repointed at a non-authoritative module,
      since the 2.0s default lets the backtracker run to completion.

    The decline is crumbed (DW-460) with the pattern that ran away, so a
    classification that never happened does not read as "no provider error"."""
    adapter = make_adapter(tmp_path)
    adapter._env_fault_patterns = (
        regex.compile(r"(a+)+$"),  # catastrophic backtracker, never matches
        regex.compile(r"!$"),  # trips instantly IF the scan is allowed to get here
    )
    monkeypatch.setattr(env_fault, "ENV_FAULT_MATCH_TIMEOUT_S", 0.1)
    _write_task_log(adapter, b"a" * 1000 + b"!\n")  # long non-matching line -> deep backtrack
    start = time.monotonic()
    result = _classify(adapter, "timeout")
    assert time.monotonic() - start < 5  # bounded; did not hang on the runaway match
    assert result.env_fault is False and result.env_fault_evidence is None
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-scan-failed"]
    assert events[0]["stage"] == "match"
    assert events[0]["pattern"] == r"(a+)+$"
    assert events[0]["error"].startswith("TimeoutError: ")


def test_wait_for_completion_tolerates_transient_liveness_probe_failure(tmp_path, monkeypatch):
    """A transient transport hang (the liveness probe raising MultiplexerError, e.g.
    a 30s tmux hang) must never be read as a dead window -> crash. The tick is
    skipped; once the probe recovers and the session's turn-end lands, the run
    completes normally (the 0.7.7 stall-hardening rule: don't roll back a
    possibly-working session)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)

    probe_calls = {"n": 0}

    def flaky_alive(handle):
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            raise MultiplexerError("transient tmux hang")  # transport hiccup, not death
        return True  # recovered

    adapter._window_alive = flaky_alive

    def flush_terminal_spec(call_n):
        if call_n == 3:  # the session's real turn-end lands its spec
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [None, None, _stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],
        on_call=flush_terminal_spec,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"  # never "crashed"
    assert probe_calls["n"] == 2  # probe failed once, then recovered


def test_wait_for_completion_persistent_probe_failure_times_out_not_crashes(tmp_path, monkeypatch):
    """A persistent transport failure (the probe always raising MultiplexerError)
    must degrade to an honest 'timeout' when it outlasts spec.timeout_s — never a
    spurious 'crashed' (death was never actually observed)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)

    def always_hangs(handle):
        raise MultiplexerError("tmux server wedged")

    adapter._window_alive = always_hangs

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def advance(call_n):
        clock["t"] += 11.0  # each idle tick crawls toward spec.timeout_s

    adapter.watcher = _ScriptedWatcher([], on_call=advance)  # None forever
    spec = SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1"},
        timeout_s=30.0,
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"  # bounded by spec.timeout_s, not crashed


def test_tick_probe_failure_streak_crumbs_transitions_only(tmp_path, monkeypatch):
    """DW-447: a streak of raising tick probes is crumbed at its transitions only —
    one `liveness-probe-failed` (`site="tick"`, `error`) at failure 1 and one
    `liveness-probe-recovered` (`failures=N`) at the first clean probe — never
    once per failed tick. heartbeat.json carries the running streak meanwhile.

    Ablation: crumb every failed tick and the single-crumb assertion fails; drop
    the heartbeat key or the recovery crumb and theirs do."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0  # isolate the probe from the stall path
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)
    probes = {"n": 0}

    def flaky(handle):
        probes["n"] += 1
        if probes["n"] <= 3:
            raise MultiplexerError(f"tmux hang {probes['n']}")
        return True

    adapter._window_alive = flaky

    def advance(call_n):
        clock["mono"] += generic.HEARTBEAT_INTERVAL_S + 1.0  # one heartbeat per tick

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=200.0))

    assert result.status == "timeout"  # verdict unchanged
    (failed,) = _lifecycle_events(adapter, "liveness-probe-failed")
    assert failed["site"] == "tick"
    assert failed["error"] == "MultiplexerError: tmux hang 1"  # the streak's first fault
    (recovered,) = _lifecycle_events(adapter, "liveness-probe-recovered")
    assert recovered["failures"] == 3
    # each heartbeat is written at the top of a tick, before that tick's probe
    assert [hb["probe_failures"] for hb in heartbeats][:5] == [0, 1, 2, 3, 0]
    (fired,) = _lifecycle_events(adapter, "timeout-fired")
    assert fired["probe_failures"] == 0  # the streak had recovered by the deadline


def test_timeout_under_probe_failure_streak_carries_streak(tmp_path, monkeypatch):
    """DW-447 acceptance: a probe raising on the last N no-event ticks up to the
    deadline leaves one `liveness-probe-failed` crumb, `timeout-fired` carrying
    `probe_failures=N`, and a heartbeat that showed the nonzero streak.

    Ablation: drop `probe_failures` from `timeout-fired` and this fails."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)

    def wedged(handle):
        raise MultiplexerError("tmux server wedged")

    adapter._window_alive = wedged

    def advance(call_n):
        clock["mono"] += generic.HEARTBEAT_INTERVAL_S + 1.0

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))

    assert result.status == "timeout"
    assert adapter.watcher.calls == 4
    assert len(_lifecycle_events(adapter, "liveness-probe-failed")) == 1
    assert _lifecycle_events(adapter, "liveness-probe-recovered") == []
    (fired,) = _lifecycle_events(adapter, "timeout-fired")
    assert fired["probe_failures"] == 4
    assert max(hb["probe_failures"] for hb in heartbeats) > 0


def test_wait_for_completion_genuine_window_death_still_crashes(tmp_path, monkeypatch):
    """The transient-tolerance must not disable real crash detection: a probe that
    cleanly returns False (dead window -> list_window_ids returned [], no exception)
    is still a crash."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False  # genuinely dead

    adapter.watcher = _ScriptedWatcher([])  # None on the first idle tick
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "crashed"


class _SessionProbeMux:
    """Mux stand-in exposing only what `_session_vanished` asks: has_session, and
    the list_window_ids that confirms its False (DW-459). ``windows`` defaults to
    the proved-gone `[]`; an Exception there is a confirm that raises."""

    def __init__(self, answer, windows=()):
        self._answer = answer
        self._windows = windows
        self.calls: list[str] = []
        self.listed: list[str] = []

    def has_session(self, name):
        self.calls.append(name)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer

    def list_window_ids(self, session):
        self.listed.append(session)
        if isinstance(self._windows, Exception):
            raise self._windows
        return list(self._windows)


@pytest.mark.parametrize(
    ("has_session", "expect_vanished"),
    [
        (False, True),  # the session itself is gone: something destroyed it
        (True, False),  # session alive, window gone: the CLI exited
        (MultiplexerError("server wedged"), False),  # unknown is not vanished
    ],
)
def test_window_death_distinguishes_a_destroyed_session_from_an_exited_cli(
    tmp_path, monkeypatch, has_session, expect_vanished
):
    """#489: `list_window_ids` answers [] for a dead window AND for a session that
    no longer exists, so the crash verdict alone cannot say which happened. The
    verdict is `crashed` either way — only the diagnosis differs."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    adapter.mux = _SessionProbeMux(has_session)

    adapter.watcher = _ScriptedWatcher([])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "crashed"
    assert result.session_vanished is expect_vanished
    assert adapter.mux.calls == [adapter.session_name]
    # Only a negative lookup is confirmed (DW-459); a live or unaskable session
    # never reaches the listing.
    assert adapter.mux.listed == ([adapter.session_name] if has_session is False else [])
    # The durable half of the diagnosis: the CHANGELOG promises this
    # crumb, and without an assertion deleting the write keeps the suite green.
    crumbs = _lifecycle_events(adapter, "session-vanished")
    assert len(crumbs) == (1 if expect_vanished else 0)
    if expect_vanished:
        assert crumbs[0]["session"] == adapter.session_name
        assert crumbs[0]["status"] == "crashed"
    # DW-382: the couldn't-ask arm degrades to "not vanished" VISIBLY — a crumb
    # separates it from a mux that answered "still here". Exactly one, and only
    # on the fault arm.
    probe_failed = _lifecycle_events(adapter, "session-probe-failed")
    if isinstance(has_session, Exception):
        assert len(probe_failed) == 1
        assert probe_failed[0]["session"] == adapter.session_name
        assert probe_failed[0]["error"] == "MultiplexerError: server wedged"
    else:
        assert probe_failed == []


def _crash_with_mux(tmp_path, monkeypatch, mux):
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    adapter.mux = mux
    adapter.watcher = _ScriptedWatcher([])
    return adapter, adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))


def _psmux_answering(monkeypatch, stderr):
    """A real PsmuxMultiplexer whose every spawn exits 1 with ``stderr`` — the
    #525 transcript rows, so has_session's weak False and list_window_ids'
    `_SESSION_GONE_STDERR` classification are the shipped code, not a stub."""
    from bmad_loop.adapters.psmux_backend import PsmuxMultiplexer

    argvs: list[list[str]] = []

    def run(argv, **_kw):
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    return PsmuxMultiplexer(), argvs


def test_a_proved_gone_psmux_session_is_still_recorded_as_vanished(tmp_path, monkeypatch):
    """The genuinely-gone side of DW-459 is unchanged: psmux's own wording for a
    vanished session is in `_SESSION_GONE_STDERR`, so the confirm answers [] and
    the crumb is `session-vanished`, not a probe failure."""
    mux, argvs = _psmux_answering(monkeypatch, "psmux: no server running on session 'x'\n")
    adapter, result = _crash_with_mux(tmp_path, monkeypatch, mux)

    assert (result.status, result.session_vanished) == ("crashed", True)
    assert [a[1] for a in argvs] == ["has-session", "list-windows"]
    vanished = _lifecycle_events(adapter, "session-vanished")
    assert [(c["session"], c["status"]) for c in vanished] == [(adapter.session_name, "crashed")]
    assert _lifecycle_events(adapter, "session-probe-failed") == []


@pytest.mark.parametrize("stderr", ["psmux: Invalid session key", "psmux: connection timed out"])
def test_a_psmux_probe_fault_is_not_recorded_as_a_vanished_session(tmp_path, monkeypatch, stderr):
    """DW-459: psmux exits 1 with these while the session and its windows are
    ALIVE (the #525 transcript), and has_session maps every non-zero exit to
    False. The confirm step's listing raises on them — not proved gone — so the
    fact recorded is `session-probe-failed` (DW-382's `session`/`error` shape),
    never `session-vanished`. The verdict stays `crashed`: the flag was only
    ever its label.
    ABLATION: return `not has_session(...)` without the list_window_ids confirm
    and both rows fail on `session_vanished is True` and a `session-vanished`
    crumb."""
    mux, argvs = _psmux_answering(monkeypatch, stderr + "\n")
    adapter, result = _crash_with_mux(tmp_path, monkeypatch, mux)

    assert (result.status, result.session_vanished) == ("crashed", False)
    assert [a[1] for a in argvs] == ["has-session", "list-windows"]
    assert _lifecycle_events(adapter, "session-vanished") == []
    failed = _lifecycle_events(adapter, "session-probe-failed")
    assert [c["session"] for c in failed] == [adapter.session_name]
    assert failed[0]["error"] == (
        f"TmuxError: psmux list-windows on {adapter.session_name} exited 1 "
        f"without proving the session gone: {stderr}"
    )


def test_a_raising_confirm_is_a_probe_failure_not_a_vanishing(tmp_path, monkeypatch):
    """has_session answered False, then the confirming listing could not be taken
    at all (a transport fault): unknown is not vanished (DW-459)."""
    mux = _SessionProbeMux(False, MultiplexerError("list-windows timed out"))
    adapter, result = _crash_with_mux(tmp_path, monkeypatch, mux)

    assert (result.status, result.session_vanished) == ("crashed", False)
    assert mux.listed == [adapter.session_name]
    assert _lifecycle_events(adapter, "session-vanished") == []
    failed = _lifecycle_events(adapter, "session-probe-failed")
    assert [(c["session"], c["error"]) for c in failed] == [
        (adapter.session_name, "MultiplexerError: list-windows timed out")
    ]


def test_a_confirm_that_lists_windows_contradicts_the_negative_lookup(tmp_path, monkeypatch):
    """has_session said no, yet the session lists windows: the lookup was wrong,
    not the session gone. Recorded as a probe failure naming the contradiction."""
    mux = _SessionProbeMux(False, ["@3", "@4"])
    adapter, result = _crash_with_mux(tmp_path, monkeypatch, mux)

    assert result.session_vanished is False
    assert _lifecycle_events(adapter, "session-vanished") == []
    failed = _lifecycle_events(adapter, "session-probe-failed")
    assert [(c["session"], c["error"]) for c in failed] == [
        (
            adapter.session_name,
            "has_session denied the session but list_window_ids listed 2 window(s)",
        )
    ]


def test_session_probe_is_skipped_for_non_crash_verdicts(tmp_path, monkeypatch):
    """The probe answers "why did the window die" — a stall/timeout reached under a
    LIVE window never asks it, or an unrelated mux outage would be misattributed to
    a session the mux never touched."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter.mux = _SessionProbeMux(False)  # would say "vanished" if asked

    res = adapter._final(_dev_handle(), _dev_spec(tmp_path), "timeout", None, None)

    assert res.status == "timeout"
    assert res.session_vanished is False
    assert adapter.mux.calls == []


def test_read_back_upgrade_is_not_diagnosed_even_if_the_session_is_gone(tmp_path):
    """The deliberately-dropped case: a session reaped AFTER flushing its result
    still earns `completed`, and a completed session gets no vanished diagnosis —
    it produced something. Pinned separately because the skip test above only
    exercises a `timeout` fallback, so this branch could invert unnoticed."""
    adapter = make_adapter(tmp_path)
    adapter.mux = _SessionProbeMux(False)  # the session really is gone
    task_dir = adapter.tasks_dir / "1-1-a-dev-1"
    task_dir.mkdir(parents=True)
    (task_dir / "result.json").write_text('{"status": "done", "workflow": "dev"}')

    res = adapter._final(
        SessionHandle(task_id="1-1-a-dev-1", native_id="@1"),
        make_spec(tmp_path),
        "crashed",
        None,
        None,
    )

    assert res.status == "completed"
    assert res.session_vanished is False
    assert adapter.mux.calls == []  # never even asked


def _usage_adapter(tmp_path, profile_name, **kw) -> GenericTmuxAdapter:
    return GenericTmuxAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile(profile_name),
        **kw,
    )


def test_effective_timing_knobs_precedence(tmp_path):
    # copilot ships grace 8 / nudges 5; with no override the profile value wins
    cop = _usage_adapter(tmp_path, "copilot")
    assert cop._usage_grace_s == 8.0
    assert cop._stop_nudges == 5
    # claude ships neither -> grace 0, nudges from the global limits default (1)
    cla = _usage_adapter(tmp_path, "claude")
    assert cla._usage_grace_s == 0.0
    assert cla._stop_nudges == 1
    # an explicit [adapter]/[adapter.<stage>] override beats the profile default
    over = _usage_adapter(tmp_path, "copilot", usage_grace_s=2.0, stop_without_result_nudges=9)
    assert over._usage_grace_s == 2.0
    assert over._stop_nudges == 9


def test_effective_nudges_fall_back_to_global_limits(tmp_path):
    # claude carries no profile nudge value, so the global limits value flows through
    cla = GenericTmuxAdapter(
        run_dir=tmp_path / "run",
        policy=Policy(limits=LimitsPolicy(stop_without_result_nudges=4)),
        profile=get_profile("claude"),
    )
    assert cla._stop_nudges == 4
    # the copilot profile floor still wins over a lower global default
    cop = GenericTmuxAdapter(
        run_dir=tmp_path / "run2",
        policy=Policy(limits=LimitsPolicy(stop_without_result_nudges=2)),
        profile=get_profile("copilot"),
    )
    assert cop._stop_nudges == 5


def test_read_usage_polls_for_late_metrics(tmp_path, monkeypatch):
    # copilot ships usage_grace_s = 8.0, so read_usage retries until metrics land
    adapter = _usage_adapter(tmp_path, "copilot")
    usage = TokenUsage(input_tokens=10)
    calls: list[str] = []

    def fake_tally(parser, path):
        calls.append(parser)
        return (None, False) if len(calls) < 3 else (usage, True)

    monkeypatch.setattr(generic, "read_usage_settled", fake_tally)
    monkeypatch.setattr(generic.time, "sleep", lambda *_: None)
    result = SessionResult(status="completed", transcript_path=str(tmp_path / "events.jsonl"))
    assert adapter.read_usage(result) is usage
    assert len(calls) == 3  # polled past the early None reads


def test_read_usage_single_read_when_no_grace(tmp_path, monkeypatch):
    # claude has usage_grace_s = 0.0 -> read exactly once, never sleeps
    adapter = _usage_adapter(tmp_path, "claude")
    calls: list[str] = []

    def fake_tally(parser, path):
        calls.append(parser)
        return None, True

    def no_sleep(*_):
        raise AssertionError("read_usage must not sleep when the grace is 0")

    monkeypatch.setattr(generic, "read_usage_settled", fake_tally)
    monkeypatch.setattr(generic.time, "sleep", no_sleep)
    result = SessionResult(status="completed", transcript_path=str(tmp_path / "x.jsonl"))
    assert adapter.read_usage(result) is None
    assert len(calls) == 1


COPILOT_TWO_TURNS = (
    Path(__file__).parent
    / "fixtures"
    / "copilot-1.0.105"
    / "session-state"
    / "c0000000-0000-4000-8000-000000000002"
    / "events.jsonl"
)


def _copilot_cut_after_first_checkpoint(tmp_path):
    """``(path, rest)``: the real two-turn capture cut right after the second
    turn's agentStop `hook.end`, before its checkpoint (the transcript the
    post-session read can meet), and the lines still to come."""
    lines = COPILOT_TWO_TURNS.read_text(encoding="utf-8").splitlines(keepends=True)
    checkpoints = [i for i, line in enumerate(lines) if '"session.usage_checkpoint"' in line]
    cut = checkpoints[1]  # the second turn's checkpoint, which follows its hook.end
    path = tmp_path / "events.jsonl"
    path.write_text("".join(lines[:cut]), encoding="utf-8")
    return path, "".join(lines[cut:])


def test_read_usage_waits_past_an_earlier_turn_checkpoint(tmp_path, monkeypatch):
    """An earlier turn's checkpoint already reads usage, so the grace poll
    keeps going until `session.shutdown` lands with the session totals.

    Ablation: return the first non-None read and this reads the first turn's
    518 input / 5 output / 17408 cached."""
    adapter = _usage_adapter(tmp_path, "copilot")
    path, rest = _copilot_cut_after_first_checkpoint(tmp_path)
    sleeps: list[float] = []

    def land_the_rest(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(rest)

    monkeypatch.setattr(generic.time, "sleep", land_the_rest)
    usage = adapter.read_usage(SessionResult(status="completed", transcript_path=str(path)))
    assert usage == TokenUsage(input_tokens=570, output_tokens=11, cache_read_tokens=35328)
    assert len(sleeps) == 2


def test_read_usage_keeps_an_unsettled_checkpoint_at_the_deadline(tmp_path, monkeypatch):
    """No shutdown line by the deadline: the latest checkpoint stands rather
    than None (an undercount beats untracked)."""
    adapter = _usage_adapter(tmp_path, "copilot", usage_grace_s=0.0)
    path, _ = _copilot_cut_after_first_checkpoint(tmp_path)

    def no_sleep(*_):
        raise AssertionError("grace 0 reads once")

    monkeypatch.setattr(generic.time, "sleep", no_sleep)
    usage = adapter.read_usage(SessionResult(status="completed", transcript_path=str(path)))
    assert usage == TokenUsage(input_tokens=518, output_tokens=5, cache_read_tokens=17408)


def test_read_usage_none_without_transcript(tmp_path):
    adapter = _usage_adapter(tmp_path, "copilot")
    assert adapter.read_usage(SessionResult(status="completed")) is None


def _write_fake_cli(tmp_path, script: str = FAKE_CLI):
    fake = tmp_path / "fake-cli"
    fake.write_text(script)
    fake.chmod(0o755)
    return fake


def _assert_fake_session_id(adapter, result, fallback="fake-1"):
    """The session id FAKE_CLI reported: under a profile declaring
    ``session_id_flag`` (claude) it is the UUID4 the adapter minted and pinned
    attribution to (DW-505) — the fake echoes it into result.json as ``fake_sid``
    — and ``fallback`` otherwise."""
    if adapter.profile.session_id_flag:
        assert result.session_id == result.result_json["fake_sid"]
        assert uuid.UUID(result.session_id).version == 4
    else:
        assert result.session_id == fallback


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
@pytest.mark.parametrize("profile_name", ["claude", "codex", "gemini"])
def test_tmux_end_to_end_with_fake_cli(tmp_path, private_tmux_server, profile_name):
    """Spawn a real tmux window running a fake CLI that behaves like a
    hook-instrumented session: emits SessionStart + result.json + Stop."""
    fake = _write_fake_cli(tmp_path)
    # extra_args=() drops the bypass flags so the rendered prompt is the last argv
    # entry for every profile (claude/codex positional, gemini behind -i).
    adapter = make_adapter(tmp_path, profile_name=profile_name, binary=str(fake), extra_args=())
    spec_env = {
        "BMAD_LOOP_MODE": "1",
        "BMAD_LOOP_RUN_DIR": str(adapter.run_dir),
        "BMAD_LOOP_EVENTS_DIR": str(adapter.watcher.events_dir),
        "BMAD_LOOP_TASK_ID": "t-int-1",
    }
    spec = SessionSpec(
        task_id="t-int-1",
        role="dev",
        prompt="/bmad-dev-auto 1-1-a",
        cwd=tmp_path,
        env=spec_env,
        timeout_s=REAL_MUX_HANG_CEILING_S,
    )
    try:
        result = adapter.run(spec)
    finally:
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )

    assert result.status == "completed"
    assert result.result_json["workflow"] == "auto-dev"
    # the fake echoes back the rendered prompt it received
    assert result.result_json["prompt"] == adapter.profile.render_prompt(spec.prompt)
    _assert_fake_session_id(adapter, result)
    # canonical prompt recorded for debugging
    assert (adapter.tasks_dir / "t-int-1" / "prompt.txt").read_text().strip() == spec.prompt


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
def test_tmux_reused_task_id_ignores_stale_artifacts(tmp_path, private_tmux_server):
    """A re-armed run reuses the task_id. A prior cycle's Stop event + result.json
    must NOT replay: start_session clears the stale result, and the launch-time
    floor makes wait_for skip the old Stop so only the fresh session counts."""
    fake = _write_fake_cli(tmp_path)
    adapter = make_adapter(tmp_path, binary=str(fake), extra_args=())
    task_id = "t-reused-1"
    # seed last cycle's leftovers, with an obviously old ts and a stale marker
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "result.json").write_text('{"workflow": "STALE"}', encoding="utf-8")
    events_dir = adapter.watcher.events_dir
    events_dir.mkdir(parents=True, exist_ok=True)
    (events_dir / f"1-{task_id}-Stop.json").write_text(
        '{"ts": 1, "event": "Stop", "task_id": "' + task_id + '", "session_id": "old"}',
        encoding="utf-8",
    )
    spec = SessionSpec(
        task_id=task_id,
        role="dev",
        prompt="/bmad-dev-auto 1-1-a",
        cwd=tmp_path,
        env={
            "BMAD_LOOP_RUN_DIR": str(adapter.run_dir),
            "BMAD_LOOP_EVENTS_DIR": str(adapter.watcher.events_dir),
            "BMAD_LOOP_TASK_ID": task_id,
        },
        timeout_s=REAL_MUX_HANG_CEILING_S,
    )
    try:
        result = adapter.run(spec)
    finally:
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )

    assert result.status == "completed"
    assert result.result_json["workflow"] == "auto-dev"  # fresh, not "STALE"
    _assert_fake_session_id(adapter, result)  # fresh session, not "old"


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
def test_tmux_end_to_end_with_a_relay_that_only_knows_the_legacy_dir(tmp_path, private_tmux_server):
    """The version-skew guard, end to end through real tmux: a CURRENT
    orchestrator (it exports BMAD_LOOP_EVENTS_DIR and waits on the out-of-tree
    channel) driving a session whose relay is an OLD copy that writes only to
    `<run_dir>/events`. That pairing is not exotic — the relay is copied into the
    target project at init, so every project not re-inited after an upgrade is in
    it, and without the watcher's legacy poll EVERY such session stalls to
    `session_timeout_min` instead of completing.

    Ablation guard: drop `legacy_dir` from `SignalWatcher._dirs()` and this fails
    (as a wait that idles all the way to the hang ceiling, not an assertion — which
    is precisely the production symptom)."""
    assert "$BMAD_LOOP_EVENTS_DIR" not in LEGACY_EVENTS_FAKE_CLI, "the twin still reads the new var"
    assert LEGACY_EVENTS_FAKE_CLI != FAKE_CLI, "the swap did not take"

    fake = _write_fake_cli(tmp_path, LEGACY_EVENTS_FAKE_CLI)
    adapter = make_adapter(tmp_path, binary=str(fake), extra_args=())
    spec = SessionSpec(
        task_id="t-legacy-1",
        role="dev",
        prompt="/bmad-dev-auto 1-1-a",
        cwd=tmp_path,
        env={
            "BMAD_LOOP_RUN_DIR": str(adapter.run_dir),
            "BMAD_LOOP_EVENTS_DIR": str(adapter.watcher.events_dir),
            "BMAD_LOOP_TASK_ID": "t-legacy-1",
        },
        timeout_s=REAL_MUX_HANG_CEILING_S,
    )
    try:
        result = adapter.run(spec)
    finally:
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )

    assert result.status == "completed"
    _assert_fake_session_id(adapter, result)
    # the premise, asserted rather than assumed: the events really did land in the
    # legacy location and nowhere else, so the completion came through the fallback
    assert list((adapter.run_dir / "events").glob("*.json"))
    assert not list(adapter.watcher.events_dir.glob("*.json"))


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
def test_tmux_crash_detected(tmp_path, private_tmux_server):
    """A session that dies without writing result.json -> crashed. Also the
    SessionEnd-less path (codex profile) relies on this window-death check."""
    fake = tmp_path / "fake-cli"
    fake.write_text("#!/bin/bash\nexit 1\n")
    fake.chmod(0o755)

    adapter = make_adapter(
        tmp_path, profile_name="codex", binary=str(fake), stop_without_result_nudges=0
    )
    spec = SessionSpec(
        task_id="t-crash",
        role="dev",
        prompt="x",
        cwd=tmp_path,
        env={"BMAD_LOOP_RUN_DIR": str(adapter.run_dir), "BMAD_LOOP_TASK_ID": "t-crash"},
        timeout_s=REAL_MUX_HANG_CEILING_S,
    )
    try:
        result = adapter.run(spec)
    finally:
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )
    assert result.status == "crashed"
    assert result.result_json is None


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
def test_tmux_timeout_with_flushed_spec_rescued_post_kill(tmp_path, private_tmux_server):
    """End-to-end #61 (total hook loss): the session writes its terminal spec but
    never emits any hook event, so the wait loop idles to `timeout` — a path that
    never arms the stall grace and checks no artifact. run()'s real kill then
    settles liveness, and the post-kill reconcile rescues the finished work
    through a real tmux probe + scan.

    The fake renders to its pane before writing the spec. That is not decoration:
    the #261 proof-of-work gate refuses to upgrade a session that emitted NOTHING
    (no hook event AND no pane-log growth), and a CLI that genuinely implemented a
    story always renders — the run this test stands in for logged 1.4 MB. A silent
    fake would be byte-identical to the wedge #261 is about (0-byte log, zero
    events), which is precisely what must NOT be rescued; see the companion
    test_tmux_timeout_silent_session_not_rescued."""
    impl = tmp_path / "impl"
    impl.mkdir()
    fake = tmp_path / "fake-cli"
    fake.write_text(
        "#!/bin/bash\n"
        "# finished work, but hooks are 'misconfigured': no event files at all\n"
        # Emit OVER TIME, not in one burst at startup: pipe_pane attaches after the
        # window is created, so a burst can finish before the sink exists and leave
        # a 0-byte log on a fast runner (observed on CI py3.11/3.12 while 3.13/3.14
        # passed). Spread across ~2s, well inside the 6s session timeout below.
        'for i in $(seq 1 40); do echo "implementing story 3-1: step $i of 40 ..."; '
        "sleep 0.05; done\n"
        f"printf -- '---\\nstatus: done\\nbaseline_revision: abc123\\n---\\n\\n"
        f"## Auto Run Result\\n\\nStatus: done\\nImplemented.\\n' > {impl}/spec-3-1-foo.md\n"
        "sleep 60  # stay alive so the wait loop times out under a live window\n"
    )
    fake.chmod(0o755)
    adapter = GenericDevAdapter(
        run_dir=tmp_path / f"run-{uuid.uuid4().hex[:8]}",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        binary=str(fake),
        extra_args=(),
        paths=ProjectPaths(
            project=tmp_path,
            implementation_artifacts=impl,
            planning_artifacts=tmp_path / "plan",
        ),
    )
    spec = SessionSpec(
        task_id="t-rescue",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={
            "BMAD_LOOP_RUN_DIR": str(adapter.run_dir),
            "BMAD_LOOP_TASK_ID": "t-rescue",
            "BMAD_LOOP_STORY_KEY": "3-1",
        },
        timeout_s=6.0,
    )
    try:
        result = adapter.run(spec)
    finally:
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )

    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["post_kill_reconciled"] is True


@pytest.mark.skipif(not HAVE_TMUX, reason="tmux not available")
@real_mux_e2e
def test_tmux_timeout_silent_session_not_rescued(tmp_path, private_tmux_server):
    """The #261 counterpart of the rescue above, same call path, one delta: the CLI
    wedges instantly and renders NOTHING. A qualifying spec still appears in the
    shared artifacts dir — here written by a concurrent process, exactly as a
    parallel run's merge-back did in the report — and it is newer than launch, so
    the mtime scan would adopt it and the post-kill reconcile would score a session
    that never ran as `completed:done`.

    Proof-of-work refuses it: no hook event ever arrived AND the pane log never
    grew (0 bytes — measured, the same signature as the report's wedged review
    windows). The verdict stays `timeout`, which is what the report's two control
    stories correctly received."""
    impl = tmp_path / "impl"
    impl.mkdir()
    fake = tmp_path / "fake-cli"
    # Wedges immediately: no output, no events, no writes of its own.
    fake.write_text("#!/bin/bash\nsleep 60\n")
    fake.chmod(0o755)
    adapter = GenericDevAdapter(
        run_dir=tmp_path / f"run-{uuid.uuid4().hex[:8]}",
        policy=Policy(limits=LimitsPolicy()),
        profile=get_profile("claude"),
        binary=str(fake),
        extra_args=(),
        paths=ProjectPaths(
            project=tmp_path,
            implementation_artifacts=impl,
            planning_artifacts=tmp_path / "plan",
        ),
    )
    spec = SessionSpec(
        task_id="t-silent",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={
            "BMAD_LOOP_RUN_DIR": str(adapter.run_dir),
            "BMAD_LOOP_TASK_ID": "t-silent",
            "BMAD_LOOP_STORY_KEY": "3-1",
        },
        timeout_s=6.0,
    )
    # A FOREIGN story's finished spec lands MID-WINDOW, from a separate thread
    # standing in for the concurrent run's merge-back. It must be written after
    # `run()` stamps `launched_ns`, or its mtime sits below the `since_ns` floor,
    # `find_result_artifact` discards it on that alone, and the read-back never
    # produces a candidate for the gate to refuse — the test would then pass with
    # the proof-of-work gate entirely removed (verified: it did).
    #
    # So the writer waits on the ACTUAL launch rather than a fixed sleep: the gap
    # from `run()` to `launched_ns` covers `_ensure_session`, a real `tmux
    # new-session`, and a slow or loaded box can push that past any margin picked
    # in advance — silently restoring the vacuous pass (#298 review). Capturing the
    # handle also gives the assertion below the real floor to test against.
    foreign = impl / "spec-9-9-someone-elses-story.md"
    launched: list[SessionHandle] = []
    launch_stamped = threading.Event()
    real_start_session = adapter.start_session

    def spy_start_session(session_spec):
        handle = real_start_session(session_spec)
        launched.append(handle)
        launch_stamped.set()
        return handle

    adapter.start_session = spy_start_session

    def merge_back():
        if not launch_stamped.wait(timeout=10):
            return  # the run failed to launch; the assertions below will say so
        time.sleep(0.5)  # comfortably inside the 6s session window
        foreign.write_text(
            "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
            "## Auto Run Result\n\nStatus: done\nImplemented.\n"
        )

    writer = threading.Thread(target=merge_back, daemon=True)
    writer.start()
    try:
        result = adapter.run(spec)
    finally:
        writer.join(timeout=10)
        subprocess.run(
            ["tmux", "-S", str(private_tmux_server), "kill-session", "-t", adapter.session_name],
            capture_output=True,
        )

    # The foreign spec really is a candidate the read-back would otherwise adopt: it
    # exists, qualifies, and — tested against the launch floor this session actually
    # recorded, not a permissive 0 — post-dates launch. Only the gate rejects it.
    assert launched, "start_session never ran"
    assert devcontract.is_result_artifact(foreign, since_ns=launched[0].launched_ns)
    assert result.status == "timeout"
    assert result.result_json is None
    # Below the floor is the invariant; exactly zero is merely what it happens to be.
    assert (adapter.logs_dir / "t-silent.log").stat().st_size <= (
        generic.PROOF_OF_WORK_MIN_LOG_BYTES
    )


# ------------------------------- missing-marker fallback (#224)
#
# A session (in practice: the follow-up review leg) can finalize the spec's
# frontmatter to a terminal status while omitting the `## Auto Run Result`
# marker find_result_artifact keys on. The scan-path fallback synthesizes from
# the frontmatter once the fingerprint holds stable across FM_FALLBACK_MIN_OBS
# resultless Stops (live), or on a single sighting under a dead window
# (post-kill reconcile).

_MARKERLESS_DONE = "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nAll done.\n"
_MARKERLESS_BLOCKED = "---\nstatus: blocked\n---\n\n# Story\n\nStuck.\n"


def _snap(spec_file: Path) -> SpecSnapshot:
    """A review-launch snapshot of an on-disk spec, exactly as
    ``_reset_spec_for_review`` captures it: hash + mtime + normalized fm status."""
    raw = spec_file.read_bytes()
    return SpecSnapshot(
        path=str(spec_file),
        mtime_ns=spec_file.stat().st_mtime_ns,
        sha256=hashlib.sha256(raw).hexdigest(),
        fm_status="done",
    )


def _snapshotted_spec(tmp_path, spec_file: Path, story_key="3-1") -> SessionSpec:
    """A review SessionSpec carrying the launch snapshot of ``spec_file`` (#276 M1)."""
    return dataclasses.replace(
        _dev_spec(tmp_path, story_key), role="review", spec_snapshot=_snap(spec_file)
    )


def _snapshotted_stories_spec(tmp_path, story_spec: Path, story_key="1") -> SessionSpec:
    """A review-role stories SessionSpec carrying the launch snapshot of its story
    spec (#276 M1/M2), as the engine threads for a stories-mode review leg."""
    return dataclasses.replace(
        _stories_spec(tmp_path, story_key), role="review", spec_snapshot=_snap(story_spec)
    )


def test_stories_readback_refuses_unmodified_snapshot_no_transition(tmp_path, monkeypatch):
    """#276 M1 on the stories read-back: a `done` story spec byte-identical to its
    review-launch snapshot with no transition observed is the dead-window false
    positive (a review that only bumped the mtime). The gate REFUSES synthesis
    (`unmodified-since-launch`) instead of accepting on the mtime floor alone."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    spec = _snapshotted_stories_spec(tmp_path, story)  # snapshot == current bytes
    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    (crumb,) = _breadcrumbs(adapter)  # keyed by handle.task_id (3-1-dev-1)
    assert crumb["verdict"] == "unmodified-since-launch"


def test_stories_readback_transition_beats_snapshot(tmp_path, monkeypatch):
    """M2 outranks M1 on the stories path too: with a recorded transition the same
    byte-identical `done` spec synthesizes (the review provably ran)."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    spec = _snapshotted_stories_spec(tmp_path, story)
    adapter._fm_transition_obs["3-1-dev-1"] = "in-review"  # keyed by handle.task_id
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj is not None and rj["status"] == "done"
    assert _breadcrumbs(adapter) == []


def test_stories_readback_changed_bytes_synthesizes(tmp_path, monkeypatch):
    """Over-refusal guard: when the spec's bytes differ from the launch snapshot the
    gate is NEUTRAL and the read-back synthesizes as before."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    spec = _snapshotted_stories_spec(tmp_path, story)  # snapshot of the original bytes
    story.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nReviewed and done.\n",
        encoding="utf-8",
    )  # this session actually rewrote the spec
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj is not None and rj["status"] == "done"


def test_stories_readback_dev_leg_no_snapshot_accepts(tmp_path, monkeypatch):
    """Inert on a dev leg: no launch snapshot → NEUTRAL → the unchanged mtime-floor
    accept, even for a spec that would be byte-identical to some snapshot."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    rj = adapter._result_json(_dev_handle(), _stories_spec(tmp_path), wait=True)  # snap None
    assert rj is not None and rj["status"] == "done"


def test_stories_readback_snapshot_other_path_inert(tmp_path, monkeypatch):
    """The gate only bites when the resolved story spec IS the snapshotted file. A
    snapshot for a different path leaves the read-back on its normal accept."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    other = tmp_path / "epic" / "stories" / "9-other.md"
    snap = dataclasses.replace(_snap(story), path=str(other))
    spec = dataclasses.replace(_stories_spec(tmp_path), role="review", spec_snapshot=snap)
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj is not None and rj["status"] == "done"


def test_snapshot_verdict_truth_table(tmp_path):
    """Direct unit test of the shared M1/M2 decision — the anti-drift guard both the
    scan fallback and the stories read-back route through."""
    adapter, _ = make_dev_adapter(tmp_path)
    snap = SpecSnapshot(path="/x/spec.md", mtime_ns=1, sha256="deadbeef", fm_status="done")
    decide = adapter._snapshot_verdict
    V = generic._SnapVerdict
    # no snapshot / different file → NEUTRAL regardless of digest
    assert decide(same_file=False, snap=None, task_id="t", digest="deadbeef") is V.NEUTRAL
    assert decide(same_file=False, snap=snap, task_id="t", digest="deadbeef") is V.NEUTRAL
    # matching digest, no transition → REFUSE
    assert decide(same_file=True, snap=snap, task_id="t", digest="deadbeef") is V.REFUSE
    # transition observed → PROVEN, even with a matching digest
    adapter._fm_transition_obs["t"] = "in-review"
    assert decide(same_file=True, snap=snap, task_id="t", digest="deadbeef") is V.PROVEN
    # mismatched digest, no transition → NEUTRAL
    assert decide(same_file=True, snap=snap, task_id="u", digest="feed") is V.NEUTRAL
    # digest None (unreadable) → NEUTRAL
    assert decide(same_file=True, snap=snap, task_id="u", digest=None) is V.NEUTRAL


def test_frontmatter_fallback_synthesizes_on_second_stable_stop(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    # first resultless Stop: observation recorded, no harvest yet
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "terminal-frontmatter-pending"
    assert "spec-3-1-foo.md" in crumb["detail"]
    # second Stop over the identical (path, mtime, status) fingerprint: harvest
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "done"
    assert rj["workflow"] == "auto-dev"
    assert rj["baseline_commit"] == "abc123"
    assert rj["synthesized_from_frontmatter"] is True
    assert rj["escalations"] == []
    assert rj["park_asserted"] is False
    # the harvest pass writes no breadcrumb
    assert len(_breadcrumbs(adapter)) == 1


def test_frontmatter_fallback_park_cannot_assert_session_ownership(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    markerless_park = (
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n"
    )
    (impl / "spec-3-1-foo.md").write_text(markerless_park)

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)

    assert rj["status"] == "awaiting-operator"
    assert rj["park_asserted"] is False
    assert rj["synthesized_from_frontmatter"] is True


def test_frontmatter_fallback_stamps_story_key_and_dw_ids(tmp_path, monkeypatch):
    """The fallback shares _synthesize_from with the marker path, so bundle dev
    sessions get their exported dw ids stamped for verify_dev_bundle."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    spec = dataclasses.replace(
        _dev_spec(tmp_path),
        env={"BMAD_LOOP_STORY_KEY": "3-1", "BMAD_LOOP_DW_IDS": "DW-7, DW-9"},
    )
    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["story_key"] == "3-1"
    assert rj["dw_ids"] == ["DW-7", "DW-9"]


def test_frontmatter_fallback_mtime_bump_resets_counter(tmp_path, monkeypatch):
    """A spec still being written (the premature-harvest hazard: review launched
    on a done spec, first edit bumped mtime before the in-review flip) must not
    be harvested — any fingerprint change restarts the count."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    os.utime(spec_file, ns=(1_000_000_000, 1_000_000_000))
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    os.utime(spec_file, ns=(2_000_000_000, 2_000_000_000))  # the session wrote again
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    # now stable across two Stops -> harvest on the third call
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["synthesized_from_frontmatter"] is True
    verdicts = [c["verdict"] for c in _breadcrumbs(adapter)]
    assert verdicts == ["terminal-frontmatter-pending", "terminal-frontmatter-pending"]


def test_frontmatter_fallback_status_flip_clears_observations(tmp_path, monkeypatch):
    """done -> in-review (a review actually running) drops the candidate AND the
    recorded fingerprint, so a later terminal state starts the count over."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    os.utime(spec_file, ns=(1_000_000_000, 1_000_000_000))
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    spec_file.write_text("---\nstatus: in-review\n---\n\n# Story\n")
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    assert adapter._fm_fallback_obs == {}
    spec_file.write_text(_MARKERLESS_DONE)
    os.utime(spec_file, ns=(3_000_000_000, 3_000_000_000))
    # back at one observation: not harvested yet
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["synthesized_from_frontmatter"] is True


def test_frontmatter_fallback_blocked_synthesizes_critical(tmp_path, monkeypatch):
    """A marker-less blocked terminal synthesizes the same CRITICAL escalation
    stories mode produces, routing decide_dev/decide_review_session to PAUSE."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_BLOCKED)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "blocked"
    assert rj["synthesized_from_frontmatter"] is True
    (esc,) = rj["escalations"]
    assert esc["severity"] == "CRITICAL"


def test_frontmatter_fallback_ambiguous_never_harvests(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    (impl / "spec-3-2-bar.md").write_text(_MARKERLESS_DONE)
    for _ in range(3):
        assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    verdicts = {c["verdict"] for c in _breadcrumbs(adapter)}
    assert verdicts == {"ambiguous-frontmatter"}
    assert "2 terminal marker-less candidates" in _breadcrumbs(adapter)[0]["detail"]


def test_frontmatter_fallback_pre_launch_spec_is_no_artifact(tmp_path, monkeypatch):
    """A marker-less terminal spec older than the session launch is prior state,
    not this session's output — the plain no-artifact verdict stands."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    handle = _dev_handle(launched_ns=time.time_ns() + 10**12)
    assert adapter._result_json(handle, _dev_spec(tmp_path), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"


def test_frontmatter_fallback_wait_false_is_compare_only(tmp_path, monkeypatch):
    """The crash path's read-once (wait=False, live window) neither records
    observations nor writes breadcrumbs; it may only harvest a fingerprint the
    live loop already saw and that still matches."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    os.utime(spec_file, ns=(1_000_000_000, 1_000_000_000))
    # no prior observation: nothing harvested, nothing recorded, no crumb
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is None
    assert adapter._fm_fallback_obs == {}
    assert _breadcrumbs(adapter) == []
    # one live observation, then the crash read over the unchanged state harvests
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False)
    assert rj["synthesized_from_frontmatter"] is True


def test_post_kill_reconcile_rescues_markerless_done_spec(tmp_path):
    """The #224 backstop: dead window + terminal marker-less frontmatter rescues
    on a single sighting — no live observations required."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["post_kill_reconciled"] is True
    assert result.result_json["synthesized_from_frontmatter"] is True


def test_post_kill_reconcile_markerless_blocked_keeps_verdict(tmp_path):
    """The post-kill done-only gate still refuses a blocked synthesis: blocked
    carries no finished work, marker or no marker."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_BLOCKED)
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_post_kill_reconcile_markerless_ambiguous_keeps_verdict(tmp_path):
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    (impl / "spec-3-2-bar.md").write_text(_MARKERLESS_DONE)
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), original) is original


def test_wait_loop_completes_markerless_spec_on_second_stop(tmp_path, monkeypatch):
    """End-to-end through wait_for_completion: two Stops over a stable
    marker-less done spec complete the session instead of arming the stall
    grace toward the #149 livelock."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    stop = _stop_event("3-1-dev-1", "sess-1", "/t.jsonl")
    adapter.watcher = _ScriptedWatcher([stop, stop])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["synthesized_from_frontmatter"] is True


# ---------------------------- launch-state snapshot + content-hash gate (#276 M1)
#
# A review session inherits the dev pass's `done` spec. When the review is killed
# after an mtime-only bump but before it flips the frontmatter to `in-review`, the
# #224 fallback would score `done` without the review ever running. The engine now
# threads a SpecSnapshot (hash + mtime + fm status) captured at review launch; the
# fallback refuses to synthesize from a candidate still byte-identical to it — in
# every mode, live or dead-window.


def test_frontmatter_fallback_refuses_unmodified_snapshot_live(tmp_path, monkeypatch):
    """A byte-identical spec is provably untouched by this session: no wait=True
    pass ever harvests, every verdict is `unmodified-since-launch`, and the
    fingerprint dict stays empty (no observation recorded or popped)."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)
    for _ in range(3):
        assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    verdicts = {c["verdict"] for c in _breadcrumbs(adapter)}
    assert verdicts == {"unmodified-since-launch"}
    assert "byte-identical to review-launch snapshot" in _breadcrumbs(adapter)[0]["detail"]
    assert adapter._fm_fallback_obs == {}


def test_frontmatter_fallback_refuses_unmodified_snapshot_dead_window(tmp_path):
    """The kill shot: a dead window over a markerless `done` spec whose only change
    since launch is an mtime bump. The single-sighting post-kill rescue must refuse
    — returning the ORIGINAL result — and leave the dead-window lifecycle crumb."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)
    # mtime-only bump: bytes unchanged, so the hash still matches the snapshot.
    os.utime(spec_file, ns=(spec.spec_snapshot.mtime_ns + 10**9,) * 2)
    original = _unvouched()
    assert adapter._post_kill_reconcile(_dev_handle(), spec, original) is original
    events = [ln["event"] for ln in _lifecycle_lines(adapter)]
    assert "frontmatter-unmodified-refused" in events
    # a refusal is not a resultless-Stop breadcrumb (that channel is wait=True only)
    assert _breadcrumbs(adapter) == []


def test_frontmatter_fallback_snapshot_other_path_inert(tmp_path, monkeypatch):
    """The gate only fires when the candidate IS the snapshotted spec. A snapshot
    for a different path leaves the fallback on its normal fingerprint path even
    when the candidate happens to be byte-identical to that snapshot's content."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    snap = dataclasses.replace(_snap(spec_file), path=str(impl / "spec-9-9-other.md"))
    spec = dataclasses.replace(_dev_spec(tmp_path), role="review", spec_snapshot=snap)
    # not the snapshotted path -> no hash comparison -> ordinary 2-obs harvest
    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "terminal-frontmatter-pending"
    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["synthesized_from_frontmatter"] is True


def test_frontmatter_fallback_unmodified_wait_false_silent(tmp_path, monkeypatch):
    """The plain crash path (wait=False, live window) is compare-only over an
    unmodified spec: it refuses to synthesize and leaves zero crumbs of either
    kind."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)
    assert adapter._result_json(_dev_handle(), spec, wait=False) is None
    assert _breadcrumbs(adapter) == []
    assert _lifecycle_lines(adapter) == []
    assert adapter._fm_fallback_obs == {}


# ------------------------- mid-session status-transition observation (#276 M2)
#
# The engine threads a launch snapshot whose fm_status is the review's `done`
# (re-opened). On each heartbeat tick the dev adapter samples the snapshotted
# spec and records the FIRST non-terminal status it observes this session drive
# it to (in practice `in-review`). That single sighting makes a later terminal
# frontmatter deterministic proof THIS session wrote it, so the fallback
# harvests on one sighting — but the M1 hash gate still outranks it.


def _transitioned_spec(tmp_path, spec_file: Path, live_status: str = "in-review") -> SessionSpec:
    """A review spec whose launch snapshot carries `done` but whose on-disk file
    now sits at `live_status` — the state a mid-session tick observes."""
    spec_file.write_text(_MARKERLESS_DONE)  # launch state: terminal `done`
    spec = _snapshotted_spec(tmp_path, spec_file)
    spec_file.write_text(f"---\nstatus: {live_status}\n---\n\n# Story\n\nReviewing.\n")
    return spec


def _lifecycle_events(adapter, event, task_id="3-1-dev-1"):
    """Lifecycle breadcrumbs of one `event` kind — the shared filter behind the
    per-event helpers (`spec-status-transition-observed`, `contract-nudge-sent`)."""
    return [ln for ln in _lifecycle_lines(adapter, task_id) if ln["event"] == event]


def test_observe_tick_records_first_transition(tmp_path):
    """The first observed non-terminal, non-launch status is recorded once with a
    single `spec-status-transition-observed` crumb; a second tick — even a
    different non-terminal status — neither overwrites the record nor re-crumbs."""
    adapter, impl = make_dev_adapter(tmp_path)
    spec_file = impl / "spec-3-1-foo.md"
    spec = _transitioned_spec(tmp_path, spec_file)  # on disk: in-review

    adapter._observe_tick(_dev_handle(), spec)
    assert adapter._fm_transition_obs == {"3-1-dev-1": "in-review"}
    (crumb,) = _lifecycle_events(adapter, "spec-status-transition-observed")
    assert crumb["status"] == "in-review"
    assert crumb["spec"] == str(spec_file)

    # a later tick at a different non-terminal status must not overwrite or re-crumb
    spec_file.write_text("---\nstatus: in-progress\n---\n\n# Story\n\nStill.\n")
    adapter._observe_tick(_dev_handle(), spec)
    assert adapter._fm_transition_obs == {"3-1-dev-1": "in-review"}
    assert len(_lifecycle_events(adapter, "spec-status-transition-observed")) == 1


@pytest.mark.parametrize(
    "on_disk, launch_status",
    [
        ("done", "done"),  # terminal — and this review's own launch status
        ("blocked", "done"),  # terminal — belongs to the Stop harvest
        ("", "done"),  # blank/torn parse — not evidence of anything
        ("in-review", "in-review"),  # equals the launch status — not a transition
    ],
)
def test_observe_tick_ignores_terminal_blank_and_launch_status(tmp_path, on_disk, launch_status):
    """A tick records nothing when the on-disk status is terminal (`done`/
    `blocked`), a blank/torn parse, or unchanged from the snapshot's launch
    status — only a live, non-terminal transition off the launch state counts."""
    adapter, impl = make_dev_adapter(tmp_path)
    spec_file = impl / "spec-3-1-foo.md"
    if on_disk == "":
        spec_file.write_text("# Story\n\nno frontmatter\n")  # parses to status ""
    else:
        spec_file.write_text(f"---\nstatus: {on_disk}\n---\n\n# Story\n\nbody\n")
    snap = dataclasses.replace(_snap(spec_file), fm_status=launch_status)
    spec = dataclasses.replace(_dev_spec(tmp_path), role="review", spec_snapshot=snap)

    adapter._observe_tick(_dev_handle(), spec)

    assert adapter._fm_transition_obs == {}
    assert _lifecycle_events(adapter, "spec-status-transition-observed") == []


def test_observe_tick_ignores_bare_null_status(tmp_path):
    """A bare `status:` line parses to YAML null, and BOTH sides of the comparison
    read it through `status_of` — the tick here, and the launch snapshot
    `_reset_spec_for_review` captures (pinned by its sibling,
    `test_review_launch_snapshot_reads_bare_status_as_blank`). It normalizes to ""
    on both, so the `s != ""` guard drops it and no transition is fabricated.

    Written as its own case rather than a row on the parametrize above: expressing
    "a bare status line" through that helper's `f"status: {on_disk}"` template needs
    a sentinel, and a sentinel is exactly how the #358 parametrize silently
    collapsed its YAML-null row into the missing-key one."""
    adapter, impl = make_dev_adapter(tmp_path)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text("---\nstatus:\nbaseline_revision: abc123\n---\n\n# Story\n\nbody\n")
    # fm_status="" is what `_reset_spec_for_review` records for this spec.
    snap = dataclasses.replace(_snap(spec_file), fm_status="")
    spec = dataclasses.replace(_dev_spec(tmp_path), role="review", spec_snapshot=snap)

    adapter._observe_tick(_dev_handle(), spec)

    assert adapter._fm_transition_obs == {}
    assert _lifecycle_events(adapter, "spec-status-transition-observed") == []


def test_observe_tick_without_snapshot_or_unreadable_is_noop(tmp_path, monkeypatch):
    """No snapshot (every non-review session) is a pure no-op, and a torn/
    unreadable snapshot read (OSError) is a skipped sample — never a verdict —
    so neither records a transition or a crumb."""
    adapter, impl = make_dev_adapter(tmp_path)

    # (a) no snapshot at all: returns before reading anything
    adapter._observe_tick(_dev_handle(), _dev_spec(tmp_path))
    assert adapter._fm_transition_obs == {}

    # (b) a snapshot whose path raises on read: the sampling path swallows OSError
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text("---\nstatus: in-review\n---\n\n# Story\n\nx\n")
    spec = _snapshotted_spec(tmp_path, spec_file)

    def boom(_path):
        raise OSError("torn read")

    monkeypatch.setattr(generic, "read_frontmatter", boom)
    adapter._observe_tick(_dev_handle(), spec)
    assert adapter._fm_transition_obs == {}
    assert _lifecycle_lines(adapter) == []


def test_frontmatter_fallback_transition_single_sighting_harvest(tmp_path, monkeypatch):
    """A recorded transition + a terminal frontmatter whose bytes differ from the
    snapshot: the FIRST wait=True pass harvests (no 2-obs wait), the result is
    marked synthesized, the synth crumb carries transition=True, and no
    `terminal-frontmatter-pending` breadcrumb is left."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nLaunch.\n"
    )
    spec = _snapshotted_spec(tmp_path, spec_file)  # snapshot of the launch bytes
    # the review actually ran: terminal spec written, bytes differ from launch
    spec_file.write_text(_MARKERLESS_DONE)
    adapter._fm_transition_obs["3-1-dev-1"] = "in-review"

    rj = adapter._result_json(_dev_handle(), spec, wait=True)

    assert rj is not None and rj["synthesized_from_frontmatter"] is True
    assert _breadcrumbs(adapter) == []  # single-sighting: no pending crumb
    synth = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "frontmatter-synthesized"]
    assert len(synth) == 1 and synth[0]["transition"] is True


def test_frontmatter_fallback_missed_transition_stays_conservative(tmp_path, monkeypatch):
    """Snapshot present, bytes differ, but NO transition was recorded (the flip
    happened between ticks): the fallback keeps the conservative 2-observation
    fingerprint — pending on the first stable Stop, harvested on the second with
    transition=False. Content edited since the snapshot (the review actually wrote)
    leaves the M1 hash gate inert, so this is also the hash-mismatch row."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nLaunch.\n"
    )
    spec = _snapshotted_spec(tmp_path, spec_file)
    spec_file.write_text(_MARKERLESS_DONE)  # bytes differ; transition unrecorded
    assert adapter._fm_transition_obs == {}

    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "terminal-frontmatter-pending"

    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["synthesized_from_frontmatter"] is True
    synth = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "frontmatter-synthesized"]
    assert len(synth) == 1 and synth[0]["transition"] is False


def test_transition_beats_hash_gate(tmp_path, monkeypatch):
    """A recorded transition (#276 M2) OUTRANKS the M1 hash gate: a clean review that
    round-tripped `done -> in-review -> done` back to byte-identical launch bytes
    while omitting its marker still harvests — the observed transition proves it ran.
    No `unmodified-since-launch` refusal; one `frontmatter-synthesized` crumb marked
    transition=True."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)  # snapshot == current bytes
    adapter._fm_transition_obs["3-1-dev-1"] = "in-review"  # a transition WAS seen

    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    assert rj["synthesized_from_frontmatter"] is True
    assert _breadcrumbs(adapter) == []  # a harvest leaves no give-up breadcrumb
    synth = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "frontmatter-synthesized"]
    assert len(synth) == 1 and synth[0]["transition"] is True


def test_frontmatter_fallback_alias_path_recognized_as_same_spec(tmp_path, monkeypatch):
    """#5: snapshot/candidate identity is filesystem-based, not lexical. A snapshot
    recorded under a non-normalized alias of the candidate (a `..` detour to the same
    file) is still recognized as the same spec, so the M1 hash gate fires on a
    byte-identical unmodified spec instead of wrongly harvesting (a raw string compare
    would miss the alias)."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    alias = impl / ".." / impl.name / "spec-3-1-foo.md"  # same file, different spelling
    assert alias.resolve() == spec_file.resolve()
    snap = dataclasses.replace(_snap(spec_file), path=str(alias))
    spec = dataclasses.replace(_dev_spec(tmp_path), role="review", spec_snapshot=snap)

    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "unmodified-since-launch"


@pytest.mark.parametrize("exc", [OSError, RuntimeError], ids=["oserror", "symlink-loop"])
def test_same_spec_returns_resolve_faults(tmp_path, monkeypatch, exc):
    """DW-456: `_same_spec` degrades an unresolvable path to "not the same file"
    and hands the fault back for the caller to crumb. RuntimeError is caught too:
    3.11 raises it from `resolve()` on a symlink loop, which used to escape."""
    target = tmp_path / "spec.md"
    target.write_text("x")
    assert GenericDevAdapter._same_spec(target, str(target)) == (True, None)

    def loop(self, *args, **kwargs):
        raise exc("Symlink loop from 'spec.md'")

    monkeypatch.setattr(Path, "resolve", loop)
    assert GenericDevAdapter._same_spec(target, str(target)) == (
        False,
        f"{exc.__name__}: Symlink loop from 'spec.md'",
    )


def _fault_resolve_of(monkeypatch, victim: Path):
    """Make `resolve()` of one path raise the 3.11 symlink-loop RuntimeError."""
    real = Path.resolve

    def resolve(self, *args, **kwargs):
        if self == victim:
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)


@pytest.mark.parametrize("fault", [False, True], ids=["healthy", "identity-fault"])
def test_frontmatter_fallback_identity_fault_is_crumbed(tmp_path, monkeypatch, fault):
    """DW-456: an identity fault against the launch snapshot still reads NEUTRAL —
    the M1 refuse gate goes inert, so a byte-identical spec is pending rather than
    refused, exactly the old fold — but leaves `spec-identity-unreadable` (`spec`,
    `snapshot`, `error`). The healthy row refuses and crumbs nothing.

    Ablation: drop the crumb in `_snapshot_identity` and the fault row fails."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)
    if fault:
        _fault_resolve_of(monkeypatch, spec_file)

    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    (verdict,) = _breadcrumbs(adapter)
    crumbs = _lifecycle_events(adapter, "spec-identity-unreadable")
    if not fault:
        assert verdict["verdict"] == "unmodified-since-launch"
        assert crumbs == []
        return
    assert verdict["verdict"] == "terminal-frontmatter-pending"  # NEUTRAL, as before
    (crumb,) = crumbs
    assert (crumb["spec"], crumb["snapshot"]) == (str(spec_file), str(spec_file))
    assert crumb["error"] == f"RuntimeError: Symlink loop from {str(spec_file)!r}"


def test_stories_readback_identity_fault_crumbs_once_per_readback(tmp_path, monkeypatch):
    """DW-456 on the stories read-back: the grace poll re-checks identity on every
    pass, but a persistent fault is ONE `spec-identity-unreadable` per read-back
    call. The verdict is the unchanged NEUTRAL one: a non-terminal spec polls out
    to `not-terminal`.

    Ablation: drop the per-call dedupe and the single-crumb assertion fails."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.05)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", "---\nstatus: in-review\n---\n\nwip\n")
    spec = _snapshotted_stories_spec(tmp_path, story)
    _fault_resolve_of(monkeypatch, story)
    passes = {"n": 0}
    real_written = generic.GenericDevAdapter._written_this_session

    def counting(spec_path, launched_ns):
        passes["n"] += 1
        return real_written(spec_path, launched_ns)

    monkeypatch.setattr(adapter, "_written_this_session", counting)
    assert adapter._result_json(_dev_handle(), spec, wait=True) is None
    assert passes["n"] > 1  # the grace really polled more than once
    (crumb,) = _lifecycle_events(adapter, "spec-identity-unreadable")
    assert crumb["error"].startswith("RuntimeError: Symlink loop")
    (verdict,) = _breadcrumbs(adapter)
    assert verdict["verdict"] == "not-terminal"


@pytest.mark.parametrize("fault", [False, True], ids=["healthy", "digest-fault"])
def test_stories_readback_digest_fault_is_crumbed(tmp_path, monkeypatch, fault):
    """DW-456: a launch-digest read that raises still reads NEUTRAL — the refuse
    gate goes inert and the byte-identical `done` spec synthesizes, the old fold's
    verdict — but leaves `spec-digest-unreadable` (`spec`, `error`). The healthy
    row refuses (`unmodified-since-launch`) and crumbs nothing.

    Ablation: drop the crumb call and the fault row fails."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    story = _write_story_spec(tmp_path, "1", "foo", _MARKERLESS_DONE)
    spec = _snapshotted_stories_spec(tmp_path, story)
    if fault:
        real = Path.read_bytes

        def read_bytes(self):
            if self == story:
                raise PermissionError(13, "Permission denied")
            return real(self)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)

    rj = adapter._result_json(_dev_handle(), spec, wait=True)
    crumbs = _lifecycle_events(adapter, "spec-digest-unreadable")
    if not fault:
        assert rj is None
        assert _breadcrumbs(adapter)[0]["verdict"] == "unmodified-since-launch"
        assert crumbs == []
        return
    assert rj is not None and rj["status"] == "done"  # NEUTRAL, as before
    (crumb,) = crumbs
    assert (crumb["spec"], crumb["error"]) == (
        str(story),
        "PermissionError: [Errno 13] Permission denied",
    )


@pytest.mark.parametrize("mode", ["stop-readback", "one-shot", "dead-window"], ids=lambda m: m)
def test_frontmatter_fallback_unreadable_candidate_is_not_no_artifact(tmp_path, monkeypatch, mode):
    """DW-457: a marker-less candidate whose read faults still yields no result,
    but is recorded as `unreadable-spec` with the error rather than as
    `no-artifact` on the Stop read-back, and — silent before — as
    `spec-readback-failed` on the one-shot and dead-window (post-kill reconcile)
    reads.

    Ablation: drop the `_note_spec_read_fault` call and every row fails."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)

    def denied(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(generic, "read_frontmatter", denied)
    wait = mode == "stop-readback"
    sr = adapter._synth_result(
        _dev_handle(), _dev_spec(tmp_path), wait=wait, dead_window=mode == "dead-window"
    )
    assert sr is None
    error = "PermissionError: [Errno 13] Permission denied"
    if wait:
        (crumb,) = _breadcrumbs(adapter)
        assert (crumb["verdict"], crumb["detail"]) == ("unreadable-spec", f"{spec_file}: {error}")
        return
    assert _breadcrumbs(adapter) == []
    (crumb,) = _lifecycle_events(adapter, "spec-readback-failed")
    assert (crumb["reason"], crumb["spec"], crumb["error"]) == (
        "unreadable-spec",
        str(spec_file),
        error,
    )


def test_wait_loop_heartbeat_drives_observe_tick(tmp_path, monkeypatch):
    """The wait loop invokes _observe_tick inside the heartbeat-throttled block:
    the first tick always fires (last_heartbeat is None) and each later tick a
    HEARTBEAT_INTERVAL_S apart fires again, always with the session's handle."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 100.0  # let several idle ticks pass before the stall
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True

    observed: list[str] = []
    monkeypatch.setattr(
        adapter, "_observe_tick", lambda handle, spec: observed.append(handle.task_id)
    )

    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)  # frozen wall clock: the co-bound never fires
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)

    def advance(call_n):
        if call_n >= 2:  # each idle tick crosses one HEARTBEAT_INTERVAL_S (30s)
            clock["t"] += 31.0

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", "/run/events.jsonl")],  # then None forever
        on_call=advance,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "stalled"
    # the first tick plus at least one later heartbeat crossing fired the hook
    assert len(observed) >= 2 and all(tid == "3-1-dev-1" for tid in observed)


# ------------------------------ contract nudge (#276 M4)
#
# On the FIRST `terminal-frontmatter-pending` observation (a Stop that found the
# spec finalized to a terminal frontmatter status but missing its `## Auto Run
# Result` marker), the dev adapter sends ONE targeted nudge asking the skill to
# append the section it owed — repairing the omission at the source. Sent exactly
# once per session via a set never cleared within the session (marked before the
# send; `run()`'s finally evicts it afterwards, DW-107), gated by
# `limits.dev_contract_nudge`, and touching no stall counters. Frontmatter
# synthesis stays the backstop for a session that never complies.


def _record_sent(adapter):
    sent: list[str] = []
    adapter.send_text = lambda handle, text: sent.append(text)
    return sent


def test_contract_nudge_sent_on_first_pending_observation(tmp_path, monkeypatch):
    """The first pending observation sends exactly the formatted nudge, journals a
    `contract-nudge-sent` crumb, and still records the `terminal-frontmatter-
    pending` verdict — the nudge is additive, not a replacement for the fallback."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent: list[str] = []
    crumbs_at_send: list[list[dict]] = []

    def record(handle, text):
        # DW-449: the crumb is written only after the send succeeded
        crumbs_at_send.append(_lifecycle_events(adapter, "contract-nudge-sent"))
        sent.append(text)

    adapter.send_text = record
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    assert sent == [generic.CONTRACT_NUDGE_TEXT.format(spec_path=spec_file, status="done")]
    assert crumbs_at_send == [[]]  # not yet crumbed while the send was in flight
    assert _lifecycle_events(adapter, "nudge-send-failed") == []
    (crumb,) = _lifecycle_events(adapter, "contract-nudge-sent")
    assert crumb["spec"] == str(spec_file) and crumb["status"] == "done"
    (verdict,) = _breadcrumbs(adapter)
    assert verdict["verdict"] == "terminal-frontmatter-pending"
    assert adapter._contract_nudge_sent == {"3-1-dev-1"}


def test_contract_nudge_exactly_once_across_mtime_reset(tmp_path, monkeypatch):
    """#149's refill hazard cannot apply: an mtime bump resets the observation
    counter to 1, but the nudge budget is the set that is never cleared within the
    session (evicted afterwards by `run()`'s finally), so a second
    first-observation Stop over the same session sends nothing more."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    os.utime(spec_file, ns=(1_000_000_000, 1_000_000_000))

    # first pending observation -> one nudge
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    assert len(sent) == 1
    # the session wrote again: fingerprint changes, observation count resets to 1
    os.utime(spec_file, ns=(2_000_000_000, 2_000_000_000))
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    assert len(sent) == 1  # not re-nudged despite observations back at 1
    assert len(_lifecycle_events(adapter, "contract-nudge-sent")) == 1


def test_contract_nudge_not_sent_when_transition_proven(tmp_path, monkeypatch):
    """A recorded mid-session transition (#276 M2) harvests on the first sighting,
    so the record-obs branch — and its nudge — is never reached."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nLaunch.\n"
    )
    spec = _snapshotted_spec(tmp_path, spec_file)
    spec_file.write_text(_MARKERLESS_DONE)  # bytes differ from the launch snapshot
    adapter._fm_transition_obs["3-1-dev-1"] = "in-review"

    rj = adapter._result_json(_dev_handle(), spec, wait=True)

    assert rj is not None and rj["synthesized_from_frontmatter"] is True
    assert sent == []
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []


def test_contract_nudge_not_sent_on_ambiguous(tmp_path, monkeypatch):
    """Several marker-less candidates refuse to guess before the fingerprint/nudge
    branch, so no nudge is sent."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)
    (impl / "spec-3-2-bar.md").write_text(_MARKERLESS_DONE)

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "ambiguous-frontmatter"
    assert sent == []
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []


def test_contract_nudge_not_sent_on_dead_window(tmp_path):
    """A dead-window post-kill reconcile synthesizes on a single sighting via the
    wait=False path, which never reaches the nudge (wait=True only)."""
    adapter, impl = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    sent = _record_sent(adapter)
    (impl / "spec-3-1-foo.md").write_text(_MARKERLESS_DONE)

    result = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), _unvouched())

    assert result.status == "completed"  # synthesized on the dead window
    assert sent == []
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []


def test_contract_nudge_not_sent_on_unmodified_refusal(tmp_path, monkeypatch):
    """The M1 hash gate refuses a byte-identical spec before the fingerprint/nudge
    branch: a spec provably untouched by this session is not this session's to
    repair, so no nudge fires."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = _snapshotted_spec(tmp_path, spec_file)  # snapshot == current bytes

    assert adapter._result_json(_dev_handle(), spec, wait=True) is None

    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "unmodified-since-launch"
    assert sent == []
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []


def test_contract_nudge_send_failure_marks_attempted_not_sent(tmp_path, monkeypatch):
    """A raising transport still satisfies exactly-once: the task is marked BEFORE
    the send, so a `MultiplexerError` is swallowed and the next Stop attempts no
    retry. The undelivered nudge is never crumbed as sent — it leaves a
    `nudge-send-failed` (`nudge="contract"`) instead (DW-449)."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    calls = {"n": 0}

    def boom(handle, text):
        calls["n"] += 1
        raise generic.MultiplexerError("transport down")

    adapter.send_text = boom
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)

    # first observation: nudge attempted, raises, swallowed (no crash)
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    assert calls["n"] == 1
    assert adapter._contract_nudge_sent == {"3-1-dev-1"}
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []  # never reported as sent
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed")
    assert failed["nudge"] == "contract"
    assert failed["error"] == "MultiplexerError: transport down"

    # second stable Stop: task already marked -> no retry, and it harvests
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["synthesized_from_frontmatter"] is True
    assert calls["n"] == 1  # never re-sent


def test_contract_nudge_disabled_by_policy(tmp_path, monkeypatch):
    """Knob off: no send, no `contract-nudge-sent` crumb, and the fallback behaves
    exactly as it did pre-M4 (pending crumb recorded, harvest on the second Stop)."""
    adapter, impl = make_dev_adapter(
        tmp_path, policy=Policy(limits=LimitsPolicy(dev_contract_nudge=False))
    )
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)

    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    assert sent == []
    assert _lifecycle_events(adapter, "contract-nudge-sent") == []
    assert adapter._contract_nudge_sent == set()
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "terminal-frontmatter-pending"
    # pre-M4 behavior intact: harvest on the second stable Stop
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["synthesized_from_frontmatter"] is True


def test_wait_loop_contract_nudge_then_skill_appends_marker(tmp_path, monkeypatch):
    """End to end: Stop 1 finds a marker-less terminal spec and nudges; the skill
    complies by appending its `## Auto Run Result` section before Stop 2; Stop 2
    then completes via the NORMAL marker scan — no synthesis, no
    `synthesized_from_frontmatter` flag, and no second nudge."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)

    # Stop 1: marker-less -> pending + one nudge
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True) is None
    assert sent == [generic.CONTRACT_NUDGE_TEXT.format(spec_path=spec_file, status="done")]

    # the skill heeds the nudge and appends its required marker section
    spec_file.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nAll done.\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented the thing.\n"
    )

    # Stop 2: harvested by the ordinary scan, not the fallback
    rj = adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=True)
    assert rj["status"] == "done"
    assert "synthesized_from_frontmatter" not in rj
    assert len(sent) == 1  # no second nudge


# ------------------------------- authoritative-path read-back (#261)
#
# The read-back located "the artifact this session produced" by scanning the
# implementation-artifacts dir for the newest qualifying `*.md`. Under worktree
# isolation that search also covers the MAIN checkout's dir, which every
# concurrent run shares; with isolation="none" it IS that shared dir. So a
# foreign story's spec landing there after launch (a parallel run's merge-back,
# a human edit, a sweep) won on mtime and was adopted as this session's result:
# a review that produced nothing was scored `completed:done` and unreviewed code
# merged.
#
# Where the orchestrator already knows which spec the session owes — every review
# leg and every dev retry, via StoryTask.spec_file, which it literally hands the
# session in its own prompt — SessionSpec.expected_spec pins the read-back to
# that one file and the scan is never reached.

_FOREIGN_DONE = (
    "---\nstatus: done\nbaseline_revision: deadbeef\n---\n\n"
    "# Someone else's story\n\n## Auto Run Result\n\nStatus: done\nImplemented.\n"
)


def _expecting(tmp_path, spec_file: Path, story_key="3-1") -> SessionSpec:
    """A review SessionSpec pinned to the spec the orchestrator recorded (#261),
    carrying its launch snapshot too — exactly what the engine threads for a
    review leg whose story already has a spec_file."""
    return dataclasses.replace(
        _snapshotted_spec(tmp_path, spec_file, story_key), expected_spec=str(spec_file)
    )


def test_expected_spec_ignores_foreign_marker_spec(tmp_path, monkeypatch):
    """The #261 regression, marker path. Our own spec sits stripped of its marker
    (the #160 pre-review-launch strip) and the session died without rewriting it; a
    FOREIGN story's finished spec is newer. The scan would return the foreign spec
    and score it as this story's `done`."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n")
    foreign = impl / "spec-9-9-someone-elses-story.md"
    foreign.write_text(_FOREIGN_DONE)
    os.utime(foreign, ns=(2_000_000_000, 2_000_000_000))  # newest: the scan would win here

    spec = _expecting(tmp_path, ours)
    assert adapter._result_json(_dev_handle(), spec, wait=False) is None
    # ...and the unpinned spec is exactly what the bug looked like.
    assert adapter._result_json(_dev_handle(), _dev_spec(tmp_path), wait=False) is not None


def test_expected_spec_never_reaches_the_scan(tmp_path, monkeypatch):
    """Structural: with expected_spec set, the directory scan is not merely
    out-voted, it is never called."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)

    def boom(*a, **k):
        raise AssertionError("find_result_artifact must not run with expected_spec set")

    monkeypatch.setattr(generic.devcontract, "find_result_artifact", boom)
    monkeypatch.setattr(generic.devcontract, "find_frontmatter_candidates", boom)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: done\n---\n\n# Story\n")
    (impl / "spec-9-9-someone-elses-story.md").write_text(_FOREIGN_DONE)
    assert adapter._result_json(_dev_handle(), _expecting(tmp_path, ours), wait=False) is None


def test_expected_spec_synthesizes_its_own_marker_spec(tmp_path, monkeypatch):
    """Over-refusal guard: when THIS session wrote the spec it owed, the pinned
    read-back synthesizes exactly as the scan did — and stamps the session's own
    story key, not the foreign spec's."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n")
    spec = _expecting(tmp_path, ours)  # snapshot taken of the stripped spec
    (impl / "spec-9-9-someone-elses-story.md").write_text(_FOREIGN_DONE)
    ours.write_text(  # the review then finishes and appends its marker
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: done\nReviewed.\n"
    )
    rj = adapter._result_json(_dev_handle(), spec, wait=False)
    assert rj is not None and rj["status"] == "done"
    assert rj["story_key"] == "3-1"
    assert rj["spec_file"] == str(ours)


@pytest.mark.parametrize("known_spec", [False, True], ids=["scan", "known-spec"])
def test_prelaunch_park_marker_survives_unrelated_touch_without_asserting_ownership(
    tmp_path, monkeypatch, known_spec
):
    """A whole-file mtime bump cannot lend a retained park marker to this session."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    parked = (
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    ours.write_text(parked)
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = _dev_spec(tmp_path)
    if known_spec:
        spec = dataclasses.replace(spec, expected_spec=str(ours))

    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    # Rewrite only the body before the retained marker, then lift whole-file mtime
    # past launch. The old implementation treated that mtime as marker provenance.
    ours.write_text(parked.replace("# Story", "# Story\n\nUnrelated post-launch touch."))
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["status"] == "awaiting-operator"
    assert rj["park_asserted"] is False


def test_new_session_marker_asserts_park_after_launch_capture(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-progress\nbaseline_revision: abc123\n---\n\n# Story\n")
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    ours.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is True


def test_marker_readback_without_launch_capture_fails_closed(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))

    rj = adapter._result_json(_dev_handle(), spec, wait=False)

    assert rj is not None and rj["park_asserted"] is False


def test_marker_path_key_falls_back_when_resolve_raises_runtime_error(tmp_path):
    """`Path.resolve()` on a symlink loop raises RuntimeError on the 3.11 support
    floor — NOT an OSError — and raises nothing at all on 3.13. So a real loop cannot
    exercise the fallback on the dev interpreter, and a `except OSError:` guard is
    inert on the floor: the fault is injected here instead, so the row means the same
    thing on every interpreter CI runs.

    Ablation: narrow the guard back to `except OSError:` and this reddens on both
    interpreters, on the RuntimeError escaping the key builder."""

    class LoopedPath(type(Path())):
        def resolve(self, strict=False):
            raise RuntimeError("Symlink loop from 'a.md'")

    looped = LoopedPath(tmp_path / "impl" / "a.md")
    assert GenericDevAdapter._marker_path_key(looped) == str(looped.absolute())


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs a privilege")
def test_launch_capture_survives_a_looped_artifact_symlink(tmp_path, monkeypatch):
    """One looped `*.md` under the artifact dir is one unreadable marker, not an
    aborted launch. Every unpinned dev session (no `expected_spec`) globs the whole
    directory here, before the transport starts, so a stray loop used to block the
    run outright on 3.11. The loop entry is captured as `None` (`read_text` raises
    ELOOP on every interpreter) and the readable spec beside it is still captured.

    Non-vacuous only on the floor: 3.13 resolves the loop silently, so the abort
    this guards against cannot be produced there. Its sibling above injects the
    RuntimeError directly for that reason."""
    adapter, impl = make_dev_adapter(tmp_path)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nFinished.\n"
    )
    (impl / "a.md").symlink_to("b.md")
    (impl / "b.md").symlink_to("a.md")
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )

    adapter.start_session(_dev_spec(tmp_path))  # must not raise

    captured = adapter._launch_auto_run_results["3-1-dev-1"]
    assert captured is not None  # the directory enumeration itself completed
    # both loop members are unreadable markers; the real spec beside them survives
    assert list(captured.values()).count(None) == 2
    assert [fp for fp in captured.values() if fp is not None] == [
        devcontract.auto_run_result_fingerprint((impl / "spec-3-1-foo.md").read_text())
    ]


def test_launch_capture_precedes_transport_that_writes_park_marker(tmp_path, monkeypatch):
    """A child that finishes during transport startup still owns its new marker."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-progress\nbaseline_revision: abc123\n---\n\n# Story\n")
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))

    def launch(_adapter, _spec):
        ours.write_text(
            "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
            "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
            "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
        )
        os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))
        return _dev_handle(launched_ns=launch_floor)

    monkeypatch.setattr(generic.GenericAdapter, "start_session", launch)

    handle = adapter.start_session(spec)
    rj = adapter._result_json(handle, spec, wait=False)

    assert rj is not None and rj["park_asserted"] is True


def test_in_place_marker_rewrite_asserts_session_ownership(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: done\nFinished.\n"
    )
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    ours.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is True


def test_deleting_older_marker_does_not_assert_retained_last_marker(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    final_marker = "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    prefix = (
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
    )
    ours.write_text(prefix + "## Auto Run Result\n\nStatus: done\nOld.\n\n" + final_marker)
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    ours.write_text(prefix + final_marker)
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is False


def test_moved_launch_marker_does_not_assert_session_ownership(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    old = impl / "spec-old.md"
    ours = impl / "spec-3-1-foo.md"
    old.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    launch_floor = old.stat().st_mtime_ns + 1
    spec = _dev_spec(tmp_path)
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    old.rename(ours)
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is False


def test_unrelated_unreadable_markdown_does_not_poison_new_spec_capture(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "notes.md").write_bytes(b"\xff")
    ours = impl / "spec-3-1-foo.md"
    launch_floor = (impl / "notes.md").stat().st_mtime_ns + 1
    spec = _dev_spec(tmp_path)
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    ours.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is True


def test_unreadable_launch_spec_fails_closed_after_becoming_readable(tmp_path, monkeypatch):
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_bytes(b"\xff")
    launch_floor = ours.stat().st_mtime_ns + 1
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    handle = adapter.start_session(spec)

    ours.write_text(
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))

    rj = adapter._result_json(handle, spec, wait=False)
    assert rj is not None and rj["park_asserted"] is False


# ------------------------------ per-task store retention bound (DW-96, DW-107)
#
# `_launch_auto_run_results` holds one dict per launch, sized by the artifacts
# directory, so retaining an entry per session grew O(sessions x files) for the
# adapter's lifetime; its three siblings (`_fm_fallback_obs`, `_fm_transition_obs`,
# `_contract_nudge_sent`) grew O(sessions) the same way. The mixin's `run()` override
# calls `_evict_task_state` in a `finally` — the first point after every in-lifecycle
# reader (`wait_for_completion`'s read-back, `_observe_tick`'s sampler and the nudge
# budget, AND `_post_kill_reconcile`'s post-teardown rescue) that is still reached when
# `wait_for_completion` raises. Ablations: deleting the `finally` fails every row, but
# only on the entry's ABSENCE — every row stubs `adapter.kill`, so moving the pop into
# `kill()` removes it outright and proves nothing about ordering. The ablation that
# discriminates ordering is evicting at the TOP of `_post_kill_reconcile`: that fails
# only `test_launch_snapshot_outlives_the_post_kill_reconcile_readback`, on
# `verdicts[-1] is True`. Dropping a single store from `_evict_task_state` fails only
# that store's rows, and evicting by store rather than by task id fails the two
# `..._only_the_returning_task_id...` rows.

_PARK_MARKER_SPEC = (
    "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
    "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
    "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
)


def _markerless_launch(path: Path) -> int:
    """Write a marker-less in-progress spec and return the launch mtime floor, so a
    marker the session appends later is unambiguously session-authored. The floor is
    one nanosecond PAST the file's own mtime because the read-back's freshness gates
    are `>= launched_ns`: a floor equal to the pre-launch mtime would accept the spec
    as already written by this session, before it wrote anything."""
    path.write_text("---\nstatus: in-progress\nbaseline_revision: abc123\n---\n\n# Story\n")
    return path.stat().st_mtime_ns + 1


def test_run_evicts_the_launch_snapshot_it_captured(tmp_path, monkeypatch):
    """The bound itself: the snapshot lives for the whole session — the wait loop's
    own read-back still resolves ownership from it, so the verdict a normal session
    returns is unchanged — and is gone once run() returns. Asserting presence DURING
    the wait keeps the row non-vacuous: a capture that never happened would satisfy
    the post-run absence assertion too."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    launch_floor = _markerless_launch(ours)
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))
    seen = {}

    def wait(handle, running_spec):
        seen["present"] = running_spec.task_id in adapter._launch_auto_run_results
        ours.write_text(_PARK_MARKER_SPEC)  # this session appended the park marker
        os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))
        # stands in for the real wait loop's Stop handling, which read-backs here
        return SessionResult(
            status="completed",
            result_json=adapter._result_json(handle, running_spec, wait=False),
            session_id="sess",
            transcript_path="/t.jsonl",
        )

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None

    result = adapter.run(spec)

    assert seen["present"] is True
    # the in-lifecycle read-back answered from the snapshot, not from a missing key
    assert result.result_json["park_asserted"] is True
    assert spec.task_id not in adapter._launch_auto_run_results


def test_launch_snapshot_outlives_the_post_kill_reconcile_readback(tmp_path, monkeypatch):
    """Eviction must land after the LAST in-lifecycle reader, not at the kill: the
    rescue re-runs the read-back once the window is dead, and a snapshot dropped
    earlier would silently answer `False` — indistinguishable from a legitimate
    fails-closed verdict. Records the verdict the real reconcile computed."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    launch_floor = _markerless_launch(ours)
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))

    def wait(_handle, _spec):
        ours.write_text(_DONE_SPEC)  # this session appended the terminal marker
        os.utime(ours, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))
        return _unvouched("stalled")  # ... and lost its Stop

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: False  # dead → the rescue runs

    verdicts = []
    real_authored = adapter._park_marker_session_authored

    def recording(spec_path, running_spec):
        verdict = real_authored(spec_path, running_spec)
        verdicts.append(verdict)
        return verdict

    adapter._park_marker_session_authored = recording

    result = adapter.run(spec)

    # the reconcile's read-back still had attempt-relative evidence to answer from
    assert verdicts and verdicts[-1] is True
    assert result.status == "completed"
    assert result.result_json["post_kill_reconciled"] is True
    assert result.result_json["park_asserted"] is False  # a `done` marker never parks
    assert spec.task_id not in adapter._launch_auto_run_results


def test_transition_observation_outlives_the_post_kill_reconcile_rescue(tmp_path, monkeypatch):
    """The same ordering contract for `_fm_transition_obs`, which is a VERDICT input
    to the rescue, not just evidence: `_snapshot_verdict` returns PROVEN only while
    the entry is present, and PROVEN is what outranks the #276 M1 hash gate. This
    session finishes by writing its launch bytes back verbatim, so with the entry
    the fallback synthesizes and the rescue upgrades; evicted a moment earlier the
    verdict drops to REFUSE, `_frontmatter_fallback` returns None, and the session
    stays `stalled` — a silently disabled rescue, not a visibly missing key."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text(_MARKERLESS_DONE)  # launch state: terminal `done`, no marker
    spec = dataclasses.replace(
        _snapshotted_spec(tmp_path, ours), expected_spec=str(ours)
    )  # carries the M1 launch snapshot: hash + `done`
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )

    def wait(handle, running_spec):
        # the review flips the spec live — the transition the tick records...
        ours.write_text("---\nstatus: in-review\n---\n\n# Story\n\nReviewing.\n")
        adapter._observe_tick(handle, running_spec)
        # ...then finishes by restoring byte-identical launch content, which the
        # M1 hash gate alone would refuse as an unmodified spec
        ours.write_text(_MARKERLESS_DONE)
        return _unvouched("stalled")  # ... and lost its Stop

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: False  # dead → the rescue runs

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json["post_kill_reconciled"] is True
    assert spec.task_id not in adapter._fm_transition_obs


def test_run_evicts_the_launch_snapshot_when_wait_raises(tmp_path, monkeypatch):
    """A raising wait_for_completion never reaches _post_kill_reconcile, so a
    post-return eviction would leak exactly the sessions an operator stop or a
    transport fault produces. The exception must reach the caller unchanged."""
    adapter, _impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    spec = _dev_spec(tmp_path)

    def raising(_handle, _spec):
        raise RuntimeError("stop requested")

    adapter.wait_for_completion = raising
    adapter.kill = lambda handle: None

    with pytest.raises(RuntimeError, match="stop requested"):
        adapter.run(spec)

    assert spec.task_id not in adapter._launch_auto_run_results


def test_run_evicts_only_the_returning_task_id(tmp_path, monkeypatch):
    """Scoped to `spec.task_id`: one adapter can have another launch in flight, and
    its snapshot must still answer the ownership question afterwards."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    theirs = impl / "spec-3-2-bar.md"
    launch_floor = _markerless_launch(theirs)
    monkeypatch.setattr(
        generic.GenericAdapter,
        "start_session",
        lambda _adapter, _spec: _dev_handle(launched_ns=launch_floor),
    )
    other = dataclasses.replace(_dev_spec(tmp_path), task_id="3-2-dev-1", expected_spec=str(theirs))
    adapter.start_session(other)  # still in flight when the first session returns

    mine = _dev_spec(tmp_path)
    adapter.wait_for_completion = lambda handle, spec: _unvouched("crashed")
    adapter.kill = lambda handle: None
    adapter.run(mine)

    assert mine.task_id not in adapter._launch_auto_run_results
    assert other.task_id in adapter._launch_auto_run_results
    # and the surviving snapshot is still usable, not merely present
    theirs.write_text(_PARK_MARKER_SPEC)
    os.utime(theirs, ns=(launch_floor + _MTIME_TICK_NS, launch_floor + _MTIME_TICK_NS))
    assert adapter._park_marker_session_authored(theirs, other) is True


def test_run_evicts_the_frontmatter_fallback_and_nudge_budget(tmp_path, monkeypatch):
    """DW-107 on the two stores the read-back fills. Both are written by the real
    in-lifecycle reader (two Stops over a marker-less terminal spec), keep their
    within-session semantics while the session runs — the nudge fires exactly once,
    the second sighting synthesizes — and are gone once `run()` returns. Asserting
    presence DURING the wait keeps the row non-vacuous: stores that were never
    written would satisfy the post-run absence assertions too."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    sent = _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(spec_file))
    seen = {}

    def wait(handle, running_spec):
        # Stop 1: pending fingerprint recorded, plus the one contract nudge
        assert adapter._result_json(handle, running_spec, wait=True) is None
        seen["nudges_after_stop_1"] = len(sent)
        # Stop 2: same fingerprint, second sighting -> synthesis, no second nudge
        rj = adapter._result_json(handle, running_spec, wait=True)
        seen["synthesized"] = rj is not None and rj.get("synthesized_from_frontmatter")
        seen["nudges"] = len(sent)
        seen["obs"] = running_spec.task_id in adapter._fm_fallback_obs
        seen["budget"] = running_spec.task_id in adapter._contract_nudge_sent
        return SessionResult(
            status="completed", result_json=rj, session_id="sess", transcript_path="/t.jsonl"
        )

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None

    result = adapter.run(spec)

    assert seen == {
        "nudges_after_stop_1": 1,
        "synthesized": True,
        "nudges": 1,  # the budget held for the whole session
        "obs": True,
        "budget": True,
    }
    assert result.result_json["synthesized_from_frontmatter"] is True
    assert spec.task_id not in adapter._fm_fallback_obs
    assert spec.task_id not in adapter._contract_nudge_sent


def test_run_evicts_the_transition_observation(tmp_path, monkeypatch):
    """DW-107 on `_fm_transition_obs`, whose writer is the heartbeat sampler rather
    than the read-back. The tick records the transition mid-session and a second
    tick still finds it (recorded once, never re-crumbed — the within-session
    semantics); `run()`'s `finally` is what ends its life."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    spec_file = impl / "spec-3-1-foo.md"
    spec = _transitioned_spec(tmp_path, spec_file)
    seen = {}

    def wait(handle, running_spec):
        adapter._observe_tick(handle, running_spec)
        adapter._observe_tick(handle, running_spec)
        seen["obs"] = dict(adapter._fm_transition_obs)
        seen["crumbs"] = len(_lifecycle_events(adapter, "spec-status-transition-observed"))
        return _unvouched("stalled")

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: True  # kill "failed": no rescue, no upgrade

    adapter.run(spec)

    assert seen["obs"] == {"3-1-dev-1": "in-review"}
    assert seen["crumbs"] == 1
    assert spec.task_id not in adapter._fm_transition_obs


def test_run_evicts_the_sibling_stores_when_wait_raises(tmp_path, monkeypatch):
    """The siblings need the same `finally` the launch snapshot has: a raising
    `wait_for_completion` never reaches `_post_kill_reconcile`, so a post-return
    eviction would leak exactly the sessions an operator stop or a transport fault
    produces. The exception must still reach the caller unchanged."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    _record_sent(adapter)
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text(_MARKERLESS_DONE)
    spec = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(spec_file))

    def raising(handle, running_spec):
        # one real Stop first, so there is something to leak
        assert adapter._result_json(handle, running_spec, wait=True) is None
        adapter._fm_transition_obs[running_spec.task_id] = "in-review"
        raise RuntimeError("stop requested")

    adapter.wait_for_completion = raising
    adapter.kill = lambda handle: None

    with pytest.raises(RuntimeError, match="stop requested"):
        adapter.run(spec)

    assert spec.task_id not in adapter._fm_fallback_obs
    assert spec.task_id not in adapter._fm_transition_obs
    assert spec.task_id not in adapter._contract_nudge_sent


def test_run_evicts_only_the_returning_task_ids_sibling_stores(tmp_path, monkeypatch):
    """Scoped to `spec.task_id`, like the launch snapshot: a second dev session in
    flight on the same adapter keeps its observation AND its spent nudge budget —
    clearing by store rather than by task id would re-nudge a session that had
    already been nudged, the exact #149 refill hazard the budget exists to close."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    sent = _record_sent(adapter)

    theirs = impl / "spec-3-2-bar.md"
    theirs.write_text(_MARKERLESS_DONE)
    other = dataclasses.replace(
        _dev_spec(tmp_path, "3-2"), task_id="3-2-dev-1", expected_spec=str(theirs)
    )
    other_handle = SessionHandle(task_id="3-2-dev-1", native_id="@2")
    # the other session is mid-flight: nudged once, with a pending fingerprint
    assert adapter._result_json(other_handle, other, wait=True) is None
    adapter._fm_transition_obs[other.task_id] = "in-review"

    ours = impl / "spec-3-1-foo.md"
    ours.write_text(_MARKERLESS_DONE)
    mine = dataclasses.replace(_dev_spec(tmp_path), expected_spec=str(ours))

    def wait(handle, running_spec):
        assert adapter._result_json(handle, running_spec, wait=True) is None
        adapter._fm_transition_obs[running_spec.task_id] = "in-review"
        return _unvouched("crashed")

    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: True

    adapter.run(mine)

    assert mine.task_id not in adapter._fm_fallback_obs
    assert mine.task_id not in adapter._fm_transition_obs
    assert mine.task_id not in adapter._contract_nudge_sent
    # the in-flight session's entries survive...
    assert adapter._fm_transition_obs[other.task_id] == "in-review"
    assert other.task_id in adapter._fm_fallback_obs
    # ...and are still usable: its spec is rewritten, resetting the observation
    # counter to 1 — the surviving budget is what keeps that from re-nudging.
    nudges_before = len(sent)
    os.utime(theirs, ns=(3 * _MTIME_TICK_NS, 3 * _MTIME_TICK_NS))
    assert adapter._result_json(other_handle, other, wait=True) is None
    assert len(sent) == nudges_before


def test_eviction_is_a_noop_when_start_session_raised_pre_capture(tmp_path, monkeypatch):
    """Eviction must never manufacture an exception. `start_session` runs INSIDE the
    `try` the mixin's `finally` guards, so a launch that dies before anything was
    recorded still reaches `_evict_task_state` with five empty stores — and the
    operator must see the transport fault, not a `KeyError` raised while cleaning
    up after it. This is why the seam uses `pop(..., None)` / `discard`, never
    `del` / `remove`: `del` on an absent key would REPLACE the real exception."""
    adapter, _impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)

    def boom(_cwd):
        # raises from inside `_capture_launch_auto_run_results`, before its
        # `self._launch_auto_run_results[spec.task_id] = ...` assignment
        raise RuntimeError("artifacts dir unreadable")

    adapter._artifact_dirs = boom
    adapter.kill = lambda handle: None
    spec = _dev_spec(tmp_path)  # no expected_spec -> the capture takes the scan path

    with pytest.raises(RuntimeError, match="artifacts dir unreadable"):
        adapter.run(spec)

    assert adapter._launch_auto_run_results == {}
    assert adapter._fm_fallback_obs == {}
    assert adapter._fm_transition_obs == {}
    assert adapter._contract_nudge_sent == set()
    assert adapter._last_resultless == {}


# ------------------------------ last resultless verdict on the result (#780)
#
# A spec nested under `impl/stories/` is outside the flat unpinned read-back, so
# every Stop crumbs `no-artifact` into resultless-stops.jsonl and the session rides
# to timeout. Nothing reads that file, so the mixin's `run()` folds the LAST crumb
# onto a non-completed result for the engine's `session-end` entry. Ablations:
# deleting the fold fails the timeout row; dropping the `status != "completed"`
# gate fails the two completed rows; dropping the pop from `_evict_task_state`
# fails the eviction rows.


def _stub_dev_lifecycle(adapter, monkeypatch, wait):
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(
        generic.GenericAdapter, "start_session", lambda _adapter, _spec: _dev_handle()
    )
    adapter.wait_for_completion = wait
    adapter.kill = lambda handle: None
    adapter._window_alive = lambda handle: False  # dead → the post-kill rescue runs


def test_run_timeout_carries_last_resultless_verdict(tmp_path, monkeypatch):
    """The #780 shape end to end through `run()`: a qualifying spec one directory
    down, a real Stop read-back that crumbs `no-artifact`, a timeout the post-kill
    rescue cannot upgrade (the scan stays flat). The LAST crumb rides the result,
    overwriting an earlier one from the same session."""
    adapter, impl = make_dev_adapter(tmp_path)
    nested = impl / "stories"
    nested.mkdir()
    (nested / "spec-3-1-foo.md").write_text(_DONE_SPEC)

    def wait(handle, running_spec):
        adapter._note_resultless_stop(running_spec.task_id, "pending", "an earlier Stop")
        assert adapter._result_json(handle, running_spec, wait=True) is None
        return _unvouched("timeout")

    _stub_dev_lifecycle(adapter, monkeypatch, wait)

    result = adapter.run(_dev_spec(tmp_path))

    assert result.status == "timeout"
    assert result.result_json is None  # diagnosed, never harvested
    assert result.resultless_verdict == "no-artifact"
    assert result.resultless_detail is not None
    assert str(impl) in result.resultless_detail
    assert "subdirectories are not searched" in result.resultless_detail
    assert _breadcrumbs(adapter)[-1]["detail"] == result.resultless_detail


def test_run_completed_carries_no_resultless_verdict(tmp_path, monkeypatch):
    """Present-only: a session that completes after an earlier empty Stop leaves
    both fields None — the crumb explained a Stop, not the session's outcome."""
    adapter, _impl = make_dev_adapter(tmp_path)

    def wait(handle, running_spec):
        assert adapter._result_json(handle, running_spec, wait=True) is None
        return SessionResult(
            status="completed",
            result_json={"status": "done"},
            session_id="sess",
            transcript_path="/t.jsonl",
        )

    _stub_dev_lifecycle(adapter, monkeypatch, wait)

    result = adapter.run(_dev_spec(tmp_path))

    assert len(_breadcrumbs(adapter)) == 1  # the earlier crumb really was written
    assert result.status == "completed"
    assert result.resultless_verdict is None
    assert result.resultless_detail is None


def test_run_rescued_result_carries_no_resultless_verdict(tmp_path, monkeypatch):
    """The fold sits after `_post_kill_reconcile`, so a stall the rescue upgrades to
    `completed` is never annotated with the Stop-time crumb it outgrew."""
    adapter, impl = make_dev_adapter(tmp_path)

    def wait(handle, running_spec):
        assert adapter._result_json(handle, running_spec, wait=True) is None
        (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)  # written after that Stop
        return _unvouched("stalled", stop_seen=True)

    _stub_dev_lifecycle(adapter, monkeypatch, wait)

    result = adapter.run(_dev_spec(tmp_path))

    assert len(_breadcrumbs(adapter)) == 1
    assert result.status == "completed"
    assert result.result_json is not None
    assert result.result_json["post_kill_reconciled"] is True
    assert result.resultless_verdict is None
    assert result.resultless_detail is None


def test_last_resultless_evicted_after_run(tmp_path, monkeypatch):
    """Same retention bound as the sibling stores: present during the session
    (non-vacuous), gone once `run()` returns, scoped to the returning task id."""
    adapter, _impl = make_dev_adapter(tmp_path)
    adapter._note_resultless_stop("3-2-dev-1", "no-artifact", "another session in flight")
    seen = {}

    def wait(handle, running_spec):
        assert adapter._result_json(handle, running_spec, wait=True) is None
        seen["present"] = running_spec.task_id in adapter._last_resultless
        return _unvouched("timeout")

    _stub_dev_lifecycle(adapter, monkeypatch, wait)
    spec = _dev_spec(tmp_path)

    adapter.run(spec)

    assert seen["present"] is True
    assert spec.task_id not in adapter._last_resultless
    assert adapter._last_resultless["3-2-dev-1"] == ("no-artifact", "another session in flight")


def test_last_resultless_evicted_when_wait_raises(tmp_path, monkeypatch):
    """A raising `wait_for_completion` skips the fold but not the `finally`; the
    exception reaches the caller unchanged."""
    adapter, _impl = make_dev_adapter(tmp_path)

    def raising(handle, running_spec):
        assert adapter._result_json(handle, running_spec, wait=True) is None
        assert running_spec.task_id in adapter._last_resultless
        raise RuntimeError("stop requested")

    _stub_dev_lifecycle(adapter, monkeypatch, raising)
    spec = _dev_spec(tmp_path)

    with pytest.raises(RuntimeError, match="stop requested"):
        adapter.run(spec)

    assert spec.task_id not in adapter._last_resultless


def test_expected_spec_ignores_foreign_markerless_spec(tmp_path, monkeypatch):
    """Same regression through the #224 missing-marker fallback, which #261 predates
    but which added a second identical mtime-only scan of the shared dir. A foreign
    marker-less `status: done` spec must not be a candidate at all — under a dead
    window it would otherwise synthesize on a single sighting."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-review\n---\n\n# Story\n")  # non-terminal: still working
    (impl / "spec-9-9-someone-elses-story.md").write_text(_MARKERLESS_DONE)

    spec = _expecting(tmp_path, ours)
    assert adapter._synth_result(_dev_handle(), spec, wait=False, dead_window=True) is None
    # Unpinned, the foreign spec is adopted on the dead window's single sighting.
    unpinned = dataclasses.replace(_dev_spec(tmp_path), role="review")
    assert adapter._synth_result(_dev_handle(), unpinned, wait=False, dead_window=True) is not None


def test_expected_spec_markerless_own_spec_still_synthesizes(tmp_path, monkeypatch):
    """Over-refusal guard for the fallback: our OWN marker-less terminal spec is
    still harvested under a dead window, and the M1/M2 gates still apply to it."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-review\n---\n\n# Story\n")
    spec = _expecting(tmp_path, ours)  # snapshot of the in-review bytes
    ours.write_text(_MARKERLESS_DONE)  # this session finalized it, marker omitted
    sr = adapter._synth_result(_dev_handle(), spec, wait=False, dead_window=True)
    assert sr is not None and sr.result_json["status"] == "done"
    assert sr.result_json["synthesized_from_frontmatter"] is True


def test_expected_spec_absent_file_is_no_result(tmp_path, monkeypatch):
    """A session that never wrote the spec it owed produced no result — and the
    pinned read-back deliberately does NOT fall back to the scan, so a foreign
    artifact cannot stand in for it."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-9-9-someone-elses-story.md").write_text(_FOREIGN_DONE)
    spec = dataclasses.replace(
        _dev_spec(tmp_path), role="review", expected_spec=str(impl / "spec-3-1-foo.md")
    )
    assert adapter._result_json(_dev_handle(), spec, wait=False) is None


def test_expected_spec_breadcrumb_names_the_pinned_path(tmp_path, monkeypatch):
    """The give-up crumb points at the spec that was owed, not at a directory list —
    the diagnostic that would have made #261 obvious in the journal."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-review\n---\n\n# Story\n")
    (impl / "spec-9-9-someone-elses-story.md").write_text(_FOREIGN_DONE)
    assert adapter._result_json(_dev_handle(), _expecting(tmp_path, ours), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert str(ours) in crumb["detail"]
    assert "at:" in crumb["detail"]
    assert "directly under" not in crumb["detail"]
    assert "subdirectories are not searched" not in crumb["detail"]
    assert "someone-elses" not in crumb["detail"]


def test_expected_spec_breadcrumb_never_probes_subdirectories(tmp_path, monkeypatch):
    """The nested probe (#780) belongs to the unpinned scan only: a pinned spec
    names the one path owed and never mentions anything one level down."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text("---\nstatus: in-review\n---\n\n# Story\n")
    nested = impl / "stories"
    nested.mkdir()
    (nested / "spec-3-1-foo.md").write_text(_DONE_SPEC, encoding="utf-8")
    assert adapter._result_json(_dev_handle(), _expecting(tmp_path, ours), wait=True) is None
    (crumb,) = _breadcrumbs(adapter)
    assert crumb["verdict"] == "no-artifact"
    assert str(ours) in crumb["detail"]
    assert str(nested) not in crumb["detail"]
    assert "never read back" not in crumb["detail"]


def test_dev_attempt_one_keeps_the_scan(tmp_path, monkeypatch):
    """Unchanged where it must be: a dev attempt 1 has no recorded spec yet (the
    skill creates it), so expected_spec is None and the mtime scan still runs."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    spec = _dev_spec(tmp_path)
    assert spec.expected_spec is None
    rj = adapter._result_json(_dev_handle(), spec, wait=False)
    assert rj is not None and rj["status"] == "done"


# ------------------------------- proof-of-work gate (#261)


def _pane_log(adapter, task_id: str, size: int) -> Path:
    adapter.logs_dir.mkdir(parents=True, exist_ok=True)
    log = adapter.logs_dir / f"{task_id}.log"
    log.write_bytes(b"x" * size)
    return log


def test_proof_of_work_refuses_silent_dead_session(tmp_path, monkeypatch):
    """A dead session with no hook event and a pane log that never grew produced
    nothing, so a read-back artifact is not its output. Keep the crash verdict."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", 0)
    res = adapter._final(_dev_handle(), _dev_spec(tmp_path), "crashed", None, None)
    assert res.status == "crashed"
    assert res.result_json is None


def test_proof_of_work_two_byte_log_is_not_work(tmp_path, monkeypatch):
    """The floor is not zero: the report's wedged windows left 0-byte AND 2-byte
    logs, so `size > 0` would have cleared one of them."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    _pane_log(adapter, "3-1-dev-1", 2)
    assert adapter._final(_dev_handle(), _dev_spec(tmp_path), "crashed", None, None).status == (
        "crashed"
    )


def test_proof_of_work_pane_log_growth_is_evidence(tmp_path, monkeypatch):
    """A session that rendered to its pane ran, so its artifact is honoured."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", generic.PROOF_OF_WORK_MIN_LOG_BYTES + 1)
    res = adapter._final(_dev_handle(), _dev_spec(tmp_path), "crashed", None, None)
    assert res.status == "completed"
    assert res.result_json["status"] == "done"


def test_proof_of_work_ended_turn_is_evidence_despite_empty_log(tmp_path, monkeypatch):
    """The two signals are ORed for a reason: on a misbound pane sink (#254/#217) a
    HEALTHY session logs zero bytes. A turn having ENDED carries it."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", 0)
    res = adapter._final(
        _dev_handle(), _dev_spec(tmp_path), "crashed", "sess-1", None, stop_seen=True
    )
    assert res.status == "completed"


def test_proof_of_work_session_id_alone_is_not_evidence(tmp_path, monkeypatch):
    """`session_id`/`transcript_path` are populated by SessionStart and SessionEnd,
    which a CLI that launched and wedged emits without doing anything. Reading them
    as proof left the gate satisfied in exactly the case it exists to catch (#298
    review): only `stop_seen` — a turn that ENDED — is the hook-side evidence."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-9-9-someone-elses-story.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", 0)
    res = adapter._final(
        _dev_handle(),
        _dev_spec(tmp_path),
        "crashed",
        "sess-1",  # SessionStart handed us a session id...
        "/t.jsonl",  # ...and a transcript path. Neither means work happened.
        stop_seen=False,
    )
    assert res.status == "crashed"
    assert res.result_json is None


def test_proof_of_work_no_pane_log_is_inert(tmp_path, monkeypatch):
    """Unknown never blocks: with no pane log at all there is no signal, and the
    gate preserves the previous behavior exactly. Reachable only for a handle this
    adapter never launched — `start_session` always leaves a log behind (see the
    dead-on-arrival test below), which is what keeps this state from swallowing the
    case the gate is for."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    assert not (adapter.logs_dir / "3-1-dev-1.log").exists()
    res = adapter._final(_dev_handle(), _dev_spec(tmp_path), "crashed", None, None)
    assert res.status == "completed"


def test_proof_of_work_dead_on_arrival_window_is_refused(tmp_path, monkeypatch):
    """A window that dies before `pipe_pane` attaches tees NOTHING, so before #298
    it left no log file at all — the inert state above — and the gate failed open on
    precisely the dead-on-arrival session it exists to refuse. `start_session` now
    creates the log empty up front, so "no tee ever attached" reports as `False`
    (rendered nothing) rather than `None` (no pane signal here).

    Driven through the REAL `start_session` with a mux whose `pipe_pane` writes
    nothing — the faithful stand-in for attaching a tee to a corpse."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    adapter._ensure_session = lambda: None  # skip the tmux server plumbing
    adapter.mux = _StartSessionMux()

    handle = adapter.start_session(_dev_spec(tmp_path))
    assert (adapter.logs_dir / "3-1-dev-1.log").stat().st_size == 0

    # The foreign spec must land AFTER launch, or its mtime sits below the
    # `since_ns` floor, the scan discards it there, and the gate is never reached —
    # the test would pass with the gate removed (verified by ablation: it did).
    #
    # Writing it "after start_session returned" is not enough to establish that on
    # Windows: `launched_ns` comes from `time.time_ns()` (a precise clock) while an
    # NTFS mtime is stamped from the coarse system-time tick (~15.6 ms), so a file
    # written a millisecond later can carry an mtime BELOW the floor. Re-stamp until
    # the precondition actually holds rather than assuming the two clocks agree.
    foreign = impl / "spec-9-9-someone-elses-story.md"
    deadline = time.monotonic() + 5.0
    while True:
        foreign.write_text(
            "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
            "## Auto Run Result\n\nStatus: done\nImplemented.\n"
        )
        if devcontract.is_result_artifact(foreign, since_ns=handle.launched_ns):
            break
        assert time.monotonic() < deadline, "foreign spec never cleared the launch floor"
        time.sleep(0.02)

    res = adapter._final(handle, _dev_spec(tmp_path), "crashed", None, None)
    assert res.status == "crashed"
    assert res.result_json is None


def test_proof_of_work_leaves_task_scoped_result_json_alone(tmp_path):
    """The gate is scoped to the shared-directory read-back, not to `_final` at
    large (#298 review). A base adapter's `tasks/<task_id>/result.json` is unique to
    this task and unlinked at launch, so its presence already proves THIS session
    wrote it — no foreign writer can reach it. Gating it could only ever discard an
    authoritative completion, so `_ResultFileMixin` declines the gate outright.
    `_UnitMux` keeps the crash-verdict `_final` call off the host multiplexer —
    the read-back upgrade skips the probe today, but that must not be what this
    test leans on."""
    adapter = make_adapter(tmp_path, mux=_UnitMux())
    task_dir = adapter.tasks_dir / "1-1-a-dev-1"
    task_dir.mkdir(parents=True)
    (task_dir / "result.json").write_text('{"status": "done", "workflow": "dev"}')
    _pane_log(adapter, "1-1-a-dev-1", 0)  # no rendering, and no Stop below

    handle = SessionHandle(task_id="1-1-a-dev-1", native_id="@1")
    res = adapter._final(handle, make_spec(tmp_path), "crashed", None, None)
    assert res.status == "completed"
    assert res.result_json["status"] == "done"


def test_proof_of_work_gates_post_kill_reconcile(tmp_path, monkeypatch):
    """The post-kill call path: the rescue is for a session that finished and
    lost its Stop, not for one that never ran."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", 0)
    stalled = SessionResult(status="stalled")
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), stalled) is stalled

    _pane_log(adapter, "3-1-dev-1", generic.PROOF_OF_WORK_MIN_LOG_BYTES + 1)
    rescued = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), stalled)
    assert rescued.status == "completed"
    assert rescued.result_json["post_kill_reconciled"] is True


def test_proof_of_work_gates_the_aborted_rescue(tmp_path, monkeypatch):
    """The #261 gate covers the abort leg (#319) exactly as it covers the others:
    a session a hard stop killed before it did anything produced nothing, so a
    qualifying artifact on disk is not its output and the `aborted` verdict
    stands. With proof-of-work the same artifact rescues it.

    Ablation: delete the `_produced_work` gate in `_post_kill_reconcile` and the
    first arm reddens with a `completed` rescue.
    """
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    adapter._window_alive = lambda handle: False
    (impl / "spec-3-1-foo.md").write_text(_DONE_SPEC)
    _pane_log(adapter, "3-1-dev-1", 0)
    aborted = SessionResult(status="aborted")
    assert adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), aborted) is aborted

    _pane_log(adapter, "3-1-dev-1", generic.PROOF_OF_WORK_MIN_LOG_BYTES + 1)
    rescued = adapter._post_kill_reconcile(_dev_handle(), _dev_spec(tmp_path), aborted)
    assert rescued.status == "completed"
    assert rescued.result_json["post_kill_reconciled"] is True


def test_proof_of_work_journals_the_refusal(tmp_path, monkeypatch):
    """The refusal is observable — a silent downgrade would be its own #261."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    _pane_log(adapter, "3-1-dev-1", 0)
    adapter._final(_dev_handle(), _dev_spec(tmp_path), "crashed", None, None)
    events = (adapter.tasks_dir / "3-1-dev-1" / "session-lifecycle.jsonl").read_text()
    assert "readback-refused-no-proof-of-work" in events


def test_expected_spec_relative_path_is_rebased_on_cwd(tmp_path, monkeypatch):
    """A relative expected_spec resolves against the session cwd, not the process
    CWD. The engine always threads an absolute path, so this is a guard against a
    future caller quietly turning the #261 fix into a work-losing false refusal."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    ours = impl / "spec-3-1-foo.md"
    ours.write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    spec = dataclasses.replace(
        _dev_spec(tmp_path), role="review", expected_spec=str(ours.relative_to(tmp_path))
    )
    rj = adapter._result_json(_dev_handle(), spec, wait=False)
    assert rj is not None and rj["spec_file"] == str(ours)


def test_log_evidence_mro_is_not_shadowed_by_the_mixin():
    """`_log_evidence` is declared inert on `_ResultFileMixin` and overridden on
    `GenericAdapter`, which owns the pane log. Both mixins sit ahead of the concrete
    adapter in the MRO, and this file already documents that hazard for `send_text` —
    so pin the resolution: if a future base reshuffle let the inert stub win, the
    proof-of-work gate would silently go dead everywhere instead of failing loudly.
    OpencodeDevAdapter has no pane log and must keep the inert one."""
    from bmad_loop.adapters.generic import GenericAdapter, _ResultFileMixin
    from bmad_loop.adapters.opencode_http import OpencodeDevAdapter

    assert GenericDevAdapter._log_evidence is GenericAdapter._log_evidence
    assert OpencodeDevAdapter._log_evidence is _ResultFileMixin._log_evidence
    # Same hazard, same reason: the gate applies to the shared-directory read-back
    # the dev mixin owns and to nothing else. An MRO that let the base default win
    # for a dev adapter would silently disarm it; one that let the dev value leak
    # onto a base adapter would start discarding authoritative task-scoped results.
    assert GenericDevAdapter._READBACK_NEEDS_PROOF_OF_WORK is True
    assert OpencodeDevAdapter._READBACK_NEEDS_PROOF_OF_WORK is True
    assert GenericTmuxAdapter._READBACK_NEEDS_PROOF_OF_WORK is False


def _fail_stat_of(monkeypatch, target: Path, exc: OSError) -> None:
    """Make `stat()` of exactly `target` raise `exc`; every other path stats
    normally (the crumb writer's own `mkdir` stats its parent)."""
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == target:
            raise exc
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)


def test_log_evidence_stat_fault_is_crumbed_once_per_session(tmp_path, monkeypatch):
    """DW-450: a stat fault on the pane log this adapter created still reads as
    None ("unknown never blocks" — both #261 and #727 verdicts unchanged), but
    leaves one `log-evidence-failed` crumb per session, however many verdict
    sites ask: `_work_verdict` and `_produced_work` both consult it on one exit.
    A later launch of the same task id (a re-armed run) crumbs afresh.

    Ablation: drop the crumb and the first assertion on it fails; drop the
    per-launch latch and the count reads 3."""
    adapter = make_adapter(tmp_path, mux=_UnitMux())
    log = _pane_log(adapter, "3-1-dev-1", 0)
    _fail_stat_of(monkeypatch, log, PermissionError(13, "Permission denied"))
    handle = _dev_handle()

    assert adapter._log_evidence(handle) is None
    assert adapter._work_verdict(handle, False, False) is True
    assert adapter._produced_work(handle, False) is True
    (crumb,) = _lifecycle_events(adapter, "log-evidence-failed")
    assert crumb["error"] == "PermissionError: [Errno 13] Permission denied"

    assert adapter._log_evidence(_dev_handle(launched_ns=1)) is None
    assert len(_lifecycle_events(adapter, "log-evidence-failed")) == 2


def test_log_evidence_absent_or_readable_log_writes_no_crumb(tmp_path):
    """The negative rows of DW-450: an absent log is the documented silent None,
    a readable one answers — neither is a fault, so neither is crumbed."""
    adapter = make_adapter(tmp_path, mux=_UnitMux())
    assert adapter._log_evidence(_dev_handle()) is None  # absent
    _pane_log(adapter, "3-1-dev-1", generic.PROOF_OF_WORK_MIN_LOG_BYTES + 1)
    assert adapter._log_evidence(_dev_handle()) is True
    assert _lifecycle_events(adapter, "log-evidence-failed") == []


def test_classify_env_fault_marks_a_dropped_suffix(tmp_path):
    """A window that dropped a SUFFIX says so. Marking only the head made a
    truncated excerpt read as a complete line that simply ended there — the one
    thing a string an operator reads out of a pause reason must not do. Both
    markers are spent from ENV_FAULT_EVIDENCE_MAX, never added on top of it."""
    adapter = make_adapter(tmp_path)
    lead = "y" * 300  # push the match past the head so both ends are cut
    _write_task_log(
        adapter, f"{lead} API Error: Connection closed mid-response {'z' * 400}\n".encode()
    )
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    ev = result.env_fault_evidence
    assert ev.startswith("…") and ev.endswith("…")
    assert len(ev) <= generic.ENV_FAULT_EVIDENCE_MAX
    assert "API Error: Connection closed mid-response" in ev


def test_classify_env_fault_slides_left_when_the_match_is_near_the_line_end(tmp_path):
    """DW-373: a match within ENV_FAULT_EVIDENCE_LEAD of the end of a long line —
    opencode's logfmt shape, where ~250 chars of metadata precede the error — is
    quoted with a FULL window slid left over the metadata, not a short stub
    starting LEAD chars before the match.

    ABLATION: replace the clamp with `max(0, match_pos - ENV_FAULT_EVIDENCE_LEAD)`
    and the excerpt shrinks to ~LEAD + match chars, reddening the length assert."""
    adapter = make_adapter(tmp_path)
    fault = "API Error: 529 Overloaded"
    assert len(fault) < env_fault.ENV_FAULT_EVIDENCE_LEAD  # match starts within LEAD of the end
    _write_task_log(adapter, f"{'m' * 400}{fault}\n".encode())
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    ev = result.env_fault_evidence
    assert len(ev) == env_fault.ENV_FAULT_EVIDENCE_MAX
    assert ev.startswith("…") and not ev.endswith("…")
    assert ev.endswith(fault)


def test_classify_env_fault_drops_the_partial_line_at_the_tail_seek(tmp_path):
    """The 64 KiB tail seek lands on an arbitrary byte, so whatever line straddles
    the window edge arrives as a fragment. Matching it would quote half a line as
    evidence — and because the cut can land mid-codepoint, its head may be a U+FFFD
    from the errors="replace" decode. The fragment is discarded."""
    adapter = make_adapter(tmp_path)
    # The byte layout is the whole test, so it is computed rather than guessed: the
    # seek must land INSIDE the matching line, and far enough into its leading junk
    # that the surviving fragment would STILL match. Otherwise the test passes for
    # the wrong reason — an earlier version padded so heavily that the matching line
    # fell entirely outside the 64 KiB window, so it went green with the
    # fragment-drop deleted and proved nothing.
    prefix = b"P" * 50
    straddler = b"J" * 200 + b"API Error: Connection closed mid-response\n"  # 242 bytes
    cut_into_line = 10
    filler = b"filler line\n"  # 12 bytes, matches nothing
    tail_bytes = generic.ENV_FAULT_TAIL_BYTES - len(straddler) + cut_into_line
    assert tail_bytes % len(filler) == 0  # exact fill; no accidental re-alignment
    _write_task_log(adapter, prefix + straddler + filler * (tail_bytes // len(filler)))

    log = adapter.logs_dir / f"{_ENV_FAULT_TASK}.log"
    size = log.stat().st_size
    seek = size - generic.ENV_FAULT_TAIL_BYTES
    assert size > generic.ENV_FAULT_TAIL_BYTES  # the tail read actually truncates
    assert len(prefix) < seek < len(prefix) + len(straddler)  # cut is inside the line
    # And the surviving fragment still carries the full pattern, so dropping it is
    # the ONLY reason this must not classify.
    assert b"API Error: Connection closed mid-response" in log.read_bytes()[seek:]

    result = _classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_evidence is None


def test_classify_env_fault_keeps_a_boundary_aligned_first_line(tmp_path):
    """Sibling of the test above, and its counterexample: when the 64 KiB seek
    happens to land on the first byte AFTER a newline, the first element is a
    COMPLETE line, not a straddling fragment. Discarding it on "the read
    truncated" alone loses a whole line — and if that line held the only
    provider-error match in the tail, the outage goes unclassified and the run
    burns a story attempt. The classifier looks at the byte before the window to
    tell the two cases apart."""
    adapter = make_adapter(tmp_path)
    # As with the straddler test, the byte layout IS the test, so it is computed
    # and then asserted: the seek must land exactly on len(prefix), i.e. one past
    # the prefix's terminating newline, and the matching line must be the only
    # match anywhere in the file.
    prefix = b"P" * 50 + b"\n"  # 51 bytes, falls outside the window
    match_line = b"J" * 10 + b"API Error: Connection closed mid-response\n"  # 52 bytes
    filler = b"filler line\n"  # 12 bytes, matches nothing
    fill = generic.ENV_FAULT_TAIL_BYTES - len(match_line)
    assert fill % len(filler) == 0  # exact fill; the seek lands where we computed
    _write_task_log(adapter, prefix + match_line + filler * (fill // len(filler)))

    log = adapter.logs_dir / f"{_ENV_FAULT_TASK}.log"
    body = log.read_bytes()
    seek = len(body) - generic.ENV_FAULT_TAIL_BYTES
    assert len(body) > generic.ENV_FAULT_TAIL_BYTES  # the tail read actually truncates
    assert seek == len(prefix)  # window opens exactly on a line boundary...
    assert body[seek - 1 : seek] == b"\n"  # ...one byte past the terminator
    assert body[seek : seek + len(match_line)] == match_line  # whole line, not a fragment
    assert body.count(b"API Error") == 1  # it is the ONLY match in the log

    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    # Equality, not containment: the surviving line is the whole line, so this
    # also fails if the fix ever kept a fragment instead.
    assert result.env_fault_evidence == "J" * 10 + "API Error: Connection closed mid-response"


def test_classify_env_fault_scans_a_truncated_window_with_no_newline(tmp_path):
    """A >tail-window log containing NO newline is a single fragment. Dropping it
    as a straddler would leave nothing to scan — trading a cosmetic half-line for
    a missed outage, which is the wrong way round. The fragment is scanned; the
    leading ellipsis marks that it is a window, not a whole line."""
    adapter = make_adapter(tmp_path)
    hit = b"API Error: Connection closed mid-response"
    _write_task_log(adapter, b"x" * (generic.ENV_FAULT_TAIL_BYTES + 10) + hit)
    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.env_fault_evidence.startswith("…")
    assert "API Error: Connection closed mid-response" in result.env_fault_evidence


@pytest.mark.parametrize("terminator", [b"\n", b"\r"], ids=["lf", "cr"])
def test_classify_env_fault_scans_a_single_oversized_terminated_line(tmp_path, terminator):
    """The same "leaves nothing to scan" case, one byte different — and the one
    the length test got wrong. A >tail-window log that IS one line but ends with a
    terminator splits to [fragment, ""], so a `len(lines) > 1` guard reads it as
    "there is more to scan", drops the fragment, and scans only "". The window has
    to be judged by whether anything SURVIVES the drop, not by how many pieces the
    split produced. \\r counts: pane captures are CR-terminated and \\r is
    normalized to \\n before the split."""
    adapter = make_adapter(tmp_path)
    hit = b"API Error: Connection closed mid-response"
    _write_task_log(adapter, b"x" * (generic.ENV_FAULT_TAIL_BYTES + 10) + hit + terminator)

    log = adapter.logs_dir / f"{_ENV_FAULT_TASK}.log"
    body = log.read_bytes()
    seek = len(body) - generic.ENV_FAULT_TAIL_BYTES
    assert seek > 0  # the tail read actually truncates
    window = body[seek:]
    # The window is ONE line plus its terminator, so the split yields exactly
    # [fragment, ""] — the layout that makes a length test the wrong question.
    assert window.count(b"\n") + window.count(b"\r") == 1
    assert window.endswith(terminator)
    assert hit in window  # the only match survives the seek, and only as the fragment

    result = _classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.env_fault_evidence.startswith("…")
    assert "API Error: Connection closed mid-response" in result.env_fault_evidence


# ------------------------------- no-work verdict (#727)
#
# `SessionResult.produced_work`: did the session do ANYTHING before it ended on a
# non-completed verdict? The hook half is a `Stop`; the timeline half is pane-log
# growth on a tick later than FIRST_FRAME_S after the loop started and before the
# first stall wake nudge. The #261 byte floor is deliberately NOT the predicate: the
# #727 capture is a 1,930-byte permission dialog rendered once, which clears it.
# The stall re-arm, the nudge arm and `_log_activity_key` are untouched — the stall
# suite above is the byte-for-byte guard.


def _steerable_clock(monkeypatch):
    """Frozen monotonic + wall clocks the test advances together, so a
    `since_ts` is a real (moving) wall timestamp rather than `_frozen_stall_clock`'s
    constant 0.0."""
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 5000.0 + (clock["t"] - 1000.0))
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    return clock


def _grow(path: Path, payload: bytes) -> None:
    with path.open("ab") as stream:
        stream.write(payload)


def test_no_work_menu_paint_then_nudge_echo_then_death(tmp_path, monkeypatch):
    """The #727 capture, tick by tick: the CLI paints its permission dialog once
    (1,930 B — over the #261 floor), sits still through the grace, the wake nudge
    confirms the dialog's default and the pane grows with the echo, then the window
    dies. `crashed`, and `produced_work` is False — neither the first frame nor the
    post-nudge echo counts as work.

    ABLATION B: drop the `> FIRST_FRAME_S` guard and the first paint counts (True).
    ABLATION C: drop the `stall_nudges_sent == 0` guard and the echo counts (True)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    # The grace must outlast FIRST_FRAME_S, as the 600 s default does by an order
    # of magnitude: otherwise the echo lands inside the startup window and the
    # FIRST_FRAME_S guard masks the nudge guard (ABLATION C then stays green).
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 1
    alive = {"v": True}
    adapter._window_alive = lambda handle: alive["v"]
    log = _pane_log(adapter, "3-1-dev-1", 0)  # start_session creates it empty
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        if call_n == 1:
            clock["t"] += 1.0  # t≈1 s: the dialog paints, once
            _grow(log, b"Do you trust the files in this folder? [Yes/No, exit]\n" * 35)
        elif call_n == 2:
            clock["t"] += 41.0  # grace elapses in silence -> nudge (t≈42 > FIRST_FRAME_S)
        elif call_n == 3:
            clock["t"] += 1.0  # the nudge's Enter confirmed "No, exit": echo + exit text
            _grow(log, b"\n> \nNo, exit\nGoodbye.\n")
        else:
            alive["v"] = False  # window dead next tick

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "crashed"
    assert [text for _, text in mux.sent] == [generic.STALL_NUDGE_TEXT]
    assert log.stat().st_size > generic.PROOF_OF_WORK_MIN_LOG_BYTES  # floor cleared…
    assert adapter._produced_work(_dev_handle(), False) is True  # …so #261 says "work"
    assert result.produced_work is False  # …and the timeline says otherwise
    assert result.stop_seen is False


def test_no_work_session_end_after_nudge_echo(tmp_path, monkeypatch):
    """The same capture ending through the CLI announcing its own exit — a
    `SessionEnd` hook after the nudge's echo — takes the SessionEnd `_final`
    arm, which must thread the verdict like the window-death arm does.

    ABLATION: drop `produced_work=produced_work()` from that one `_final` call and
    this reads True (the default)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 1
    adapter._window_alive = lambda handle: True
    log = _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        if call_n == 1:
            clock["t"] += 1.0
            _grow(log, b"Do you trust the files in this folder? [Yes/No, exit]\n" * 35)
        elif call_n == 2:
            clock["t"] += 41.0  # grace elapses -> nudge, past FIRST_FRAME_S
        elif call_n == 3:
            clock["t"] += 1.0
            _grow(log, b"\n> \nNo, exit\nGoodbye.\n")  # the echo, then SessionEnd

    session_end = HookEvent(
        ts=1,
        event="SessionEnd",
        task_id="3-1-dev-1",
        session_id="sess",
        transcript_path=None,
        path=Path("x"),
    )
    adapter.watcher = _ScriptedWatcher([None, None, None, session_end], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=100.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert [text for _, text in mux.sent] == [generic.STALL_NUDGE_TEXT]
    assert (result.status, result.produced_work) == ("crashed", False)


def test_no_work_dead_on_arrival_window(tmp_path):
    """A 0-byte log and a window dead on the first tick: `crashed`, no work."""
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._window_alive = lambda handle: False
    _pane_log(adapter, "3-1-dev-1", 0)
    adapter.watcher = _ScriptedWatcher([None])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.produced_work) == ("crashed", False)


def test_working_session_that_later_stalls_produced_work(tmp_path, monkeypatch):
    """The pane grows on a tick past FIRST_FRAME_S with no nudge sent, then falls
    silent through the grace and both nudges: `stalled`, but the session worked,
    so `produced_work` is True and the decision RETRYs as it does today."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    log = _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        if call_n == 1:
            clock["t"] += generic.FIRST_FRAME_S + 1.0  # past the startup window
            _grow(log, b"Reading src/bmad_loop/engine.py ...\n")
        else:
            clock["t"] += 41.0  # each further grace elapses in silence

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=1000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "stalled"
    assert [text for _, text in mux.sent] == [generic.STALL_NUDGE_TEXT] * 2
    assert result.produced_work is True


def test_growth_during_the_final_wait_then_death_in_the_same_tick_is_work(tmp_path, monkeypatch):
    """Output that lands during `watcher.wait_for` and is followed by window death
    in the SAME iteration: the top-of-tick sample predates the growth, so the exit
    verdict must re-sample the pane before judging. Past FIRST_FRAME_S, no nudge
    sent — `crashed`, but the session worked (`produced_work=True`).

    ABLATION: drop the `sample_frame()` call inside `produced_work()` and the exit
    judges the previous tick's key — False."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    alive = {"v": True}
    adapter._window_alive = lambda handle: alive["v"]
    log = _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        # inside wait_for: the CLI prints its last output and exits before the
        # liveness probe that follows this very call
        clock["t"] += generic.FIRST_FRAME_S + 1.0
        _grow(log, b"Wrote src/bmad_loop/engine.py\nTraceback (most recent call last):\n")
        alive["v"] = False

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.produced_work) == ("crashed", True)


def test_transcript_growth_under_a_static_pane_is_work(tmp_path, monkeypatch):
    """A misbound pane sink (#254/#217): the pane log exists at 0 bytes forever,
    but the transcript a `SessionStart` named keeps growing — the CLI is writing
    its own record. No `Stop` before the deadline: `timeout`, but the session
    worked, so `produced_work=True` and the decision keeps today's routing.

    ABLATION: drop the transcript evidence latch from `produced_work()` and this reads False."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0  # only the deadline can end this
    # the pane never grows: `_idle_adapter`'s script is replaced below, and the log
    # stays the 0-byte file `_pane_log` created

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 4:
            _grow(transcript, b'{"type":"assistant"}\n')  # the CLI's own write
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (adapter.logs_dir / "3-1-dev-1.log").stat().st_size == 0  # pane said nothing
    assert (result.status, result.produced_work) == ("timeout", True)


def test_unchanged_transcript_rewrite_is_not_new_work(tmp_path, monkeypatch):
    """An old assistant record cannot become proof merely because mtime moves.

    ABLATION: scan from byte zero on a same-size stat change and this reads True.
    """
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    transcript.write_bytes(b'{"type":"assistant"}\n')

    def script(call_n):
        if call_n == 2:
            old = transcript.stat().st_mtime_ns
            os.utime(transcript, ns=(old + 1_000_000_000, old + 1_000_000_000))
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    )
    assert (result.status, result.produced_work) == ("timeout", False)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes unavailable")
def test_transcript_scan_skips_fifo(tmp_path, monkeypatch):
    """A hook-named FIFO must not block the adapter's wait loop on open.

    ABLATION: remove the regular-file guard and the stubbed open fails.
    """
    fifo = tmp_path / "transcript.jsonl"
    os.mkfifo(fifo)
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        if path == fifo:
            raise AssertionError("transcript FIFO would block on open")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    assert generic.GenericAdapter._transcript_has_assistant_activity(str(fifo), 0) is False


@pytest.mark.parametrize(
    "setup_record",
    [
        {"type": "user", "message": "setup"},
        {"$set": {"messages": [{"id": "u1", "type": "user", "content": []}]}},
    ],
)
def test_setup_only_transcript_growth_is_not_work(tmp_path, monkeypatch, setup_record):
    """A prompt echo or metadata append before any nudge is not model output.

    ABLATION: treat any transcript stat change as work and this reads True.
    """
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0

    def script(call_n):
        if call_n == 2:
            _grow(transcript, (json.dumps(setup_record) + "\n").encode())
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    )
    assert (result.status, result.produced_work) == ("timeout", False)


def test_old_assistant_record_is_not_credited_to_a_new_user_append(tmp_path, monkeypatch):
    """Only records crossing the sampled EOF can prove post-baseline work."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    _grow(transcript, b'{"type":"assistant","message":"old"}\n')

    def script(call_n):
        if call_n == 2:
            _grow(transcript, b'{"type":"user","message":"new prompt"}\n')
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    )
    assert (result.status, result.produced_work) == ("timeout", False)


@pytest.mark.parametrize(
    ("reply_content", "produced_work"),
    [("earlier reply", False), ("continued reply", True)],
)
def test_gemini_snapshot_only_counts_new_model_content(
    tmp_path, monkeypatch, reply_content, produced_work
):
    """A `$set.messages` snapshot can replay or update a model message.

    ABLATION: credit any Gemini record in the appended snapshot and the replay
    reads True; compare IDs alone and the update reads False.
    """
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    old_reply = {"id": "g1", "type": "gemini", "content": "earlier reply"}
    _grow(transcript, (json.dumps(old_reply) + "\n").encode())

    def script(call_n):
        if call_n == 2:
            patch = {
                "$set": {
                    "messages": [
                        {**old_reply, "content": reply_content},
                        {"id": "u2", "type": "user", "content": "retry"},
                    ]
                }
            }
            _grow(transcript, (json.dumps(patch) + "\n").encode())
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    )
    assert (result.status, result.produced_work) == ("timeout", produced_work)


def test_empty_transcript_creation_is_not_work(tmp_path, monkeypatch):
    """Creating a named path with zero bytes is setup, not a model turn."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    transcript.unlink()

    def script(call_n):
        if call_n == 2:
            transcript.touch()
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(
        _dev_handle(), dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    )
    assert (result.status, result.produced_work) == ("timeout", False)


def _attempt_recorder(sent: list[str], fails: bool):
    """A `send_text` stand-in that records every attempt, then raises
    `MultiplexerError` when `fails` — a paste that landed before Enter raised."""

    def send(handle, value):
        sent.append(value)
        if fails:
            raise MultiplexerError("enter failed")

    return send


@pytest.mark.parametrize("send_fails", [False, True], ids=["delivered", "send-raised"])
def test_post_nudge_transcript_growth_is_not_work(tmp_path, monkeypatch, send_fails):
    """Even an assistant-shaped append after the loop's wake nudge needs Stop —
    and so after a nudge ATTEMPT whose send raised (DW-449: a raise can follow a
    delivered paste, so the window closes on the attempt).

    ABLATION: drop the `stall_nudges_sent` (delivered) or `stall_nudges_failed`
    (send-raised) term of the attempt guard on transcript evidence and that case
    becomes produced_work=True.
    """
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_nudges = 1
    sent: list[str] = []
    adapter.send_text = _attempt_recorder(sent, send_fails)
    alive = {"v": True}
    adapter._window_alive = lambda handle: alive["v"]

    def script(call_n):
        if call_n == 2:
            clock["t"] += 61.0  # cross grace; the adapter sends its wake nudge
        elif call_n == 3:
            _grow(transcript, b'{"type":"assistant","message":"late"}\n')
            alive["v"] = False

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert sent == [generic.STALL_NUDGE_TEXT]
    assert (result.status, result.produced_work) == ("crashed", False)


@pytest.mark.parametrize("send_fails", [False, True], ids=["delivered", "send-raised"])
def test_post_nudge_usage_sample_is_not_work(tmp_path, monkeypatch, send_fails):
    """A spend first observed after the wake nudge — delivered, or attempted with
    a raising send (DW-449) — cannot override no-work.

    ABLATION: drop the matching term of the attempt guard on `usage_seen` and
    that case reads True.
    """
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_nudges = 1
    sent: list[str] = []
    adapter.send_text = _attempt_recorder(sent, send_fails)
    adapter._sample_weighted_usage = lambda path, spec: (100 if sent else 0, None)
    alive = {"v": True}
    adapter._window_alive = lambda handle: alive["v"]

    def script(call_n):
        if call_n == 2:
            clock["t"] += 61.0
        elif call_n == 3:
            alive["v"] = False

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), token_budget=1000, token_budget_mode="warn")
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert sent == [generic.STALL_NUDGE_TEXT]
    assert (result.status, result.produced_work) == ("crashed", False)


def test_transcript_write_inside_the_first_heartbeat_interval_is_work(tmp_path, monkeypatch):
    """The transcript is written between the `SessionStart` that names it and the
    next heartbeat. The idle baseline is taken the moment the transcript is named,
    so that write is a CHANGE at the first heartbeat sample — not absorbed into
    the baseline. Static pane, no Stop, then timeout: `produced_work=True`.

    ABLATION: drop the `_sample_transcript_idle` call at first observation and the
    heartbeat sample becomes the baseline — False."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0  # inside the first heartbeat interval
            _grow(transcript, b'{"type":"assistant"}\n')
        elif call_n == 3:
            clock["t"] += 20.0  # heartbeat 2 fires at +30 and samples the change
        elif call_n == 4:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.produced_work) == ("timeout", True)


def test_transcript_scan_raises_read_faults_to_its_caller(tmp_path, monkeypatch):
    """DW-455: the staticmethod cannot crumb, so a read fault propagates instead of
    folding into False ("no model activity"); the wait loop owns the crumb.

    Ablation: restore the in-scan `except OSError: pass` and this fails."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"assistant"}\n')

    def denied(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(PermissionError):
        generic.GenericAdapter._transcript_has_assistant_activity(str(transcript), 0)


@pytest.mark.parametrize("faults", [0, 2], ids=["healthy", "fault-streak"])
def test_transcript_scan_fault_streak_crumbs_transitions_only(tmp_path, monkeypatch, faults):
    """DW-455: a transcript activity scan that raises `OSError` still reads as no
    model-side evidence — the #727 verdict is unchanged — but no longer silently:
    the streak is crumbed once at failure 1 (`transcript-scan-failed`, `error`) and
    once at the first clean scan (`transcript-scan-recovered`, `failures=N`). A
    healthy scan writes neither.

    Ablation: drop either crumb call and the fault-streak row fails; crumb every
    failed scan and its single-crumb assertion does."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    scans = {"n": 0}

    def scan(path, since_size):
        scans["n"] += 1
        if scans["n"] <= faults:
            raise PermissionError(13, "Permission denied")
        return False

    adapter._transcript_has_assistant_activity = scan

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(transcript, b'{"type":"user"}\n')  # growth that is not model work
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert (result.status, result.produced_work) == ("timeout", False)  # unchanged
    assert scans["n"] > faults + 1  # the streak closed before the session ended
    failed = _lifecycle_events(adapter, "transcript-scan-failed")
    recovered = _lifecycle_events(adapter, "transcript-scan-recovered")
    if not faults:
        assert (failed, recovered) == ([], [])
        return
    (crumb,) = failed
    assert crumb["error"] == "PermissionError: [Errno 13] Permission denied"
    (crumb,) = recovered
    assert crumb["failures"] == faults


@pytest.mark.parametrize(
    "model_record",
    [
        {"type": "assistant"},
        {"id": "g1", "type": "gemini", "content": "reply"},
        {"$set": {"messages": [{"id": "g1", "type": "gemini", "content": "reply"}]}},
        {"$set": {"messages": [{"id": "g1", "role": "model", "content": "reply"}]}},
    ],
)
def test_transcript_write_in_the_final_interval_is_work(tmp_path, monkeypatch, model_record):
    """The transcript's only write lands after the last heartbeat sample and the
    deadline elapses before another: the exit verdict compares the transcript
    against the tracker's baseline itself. `timeout`, `produced_work=True`.

    Includes Gemini's bare and `$set.messages` records. ABLATION: drop the
    transcript sample inside `produced_work()` or the model-record predicate — False."""
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    adapter._stall_grace_s = 0.0

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0
            _grow(transcript, (json.dumps(model_record) + "\n").encode())
        elif call_n == 3:
            clock["t"] += 10_000.0  # no heartbeat fires before the deadline check

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None]  # never re-sampled
    assert (result.status, result.produced_work) == ("timeout", True)


@pytest.mark.parametrize(
    ("usage", "produced_work"),
    [
        ({"inputTokens": 20, "outputTokens": 3}, True),
        ({"inputTokens": 20, "reasoningTokens": 3}, True),
        ({"inputTokens": 20, "outputTokens": 0, "reasoningTokens": 0}, False),
    ],
)
def test_copilot_metrics_in_final_interval_prove_model_work(
    tmp_path, monkeypatch, usage, produced_work
):
    """Copilot's shutdown metrics can be the first model evidence after the last
    heartbeat. Input tokens alone can come from setup and must not prove work.

    ABLATION: ignore Copilot metrics and the positive rows fail; accept any
    modelMetrics record and the input-only row fails.
    """
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False, profile_name="copilot"
    )
    adapter._stall_grace_s = 0.0

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0
            record = {
                "id": "metrics-1",
                "type": "metrics",
                "data": {"modelMetrics": {"gpt-5-mini": {"usage": usage}}},
            }
            _grow(transcript, (json.dumps(record) + "\n").encode())
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None]
    assert (result.status, result.produced_work) == ("timeout", produced_work)


@pytest.mark.parametrize(
    ("baseline_output", "final_output", "produced_work"),
    [
        (None, 3, True),
        (None, 0, False),
        (10, 11, True),
        (10, 10, False),
    ],
)
def test_codex_token_count_in_final_interval_proves_new_model_work(
    tmp_path, monkeypatch, baseline_output, final_output, produced_work
):
    """Codex can write cumulative token totals before its agent_message. A final
    output increase proves work even when the pane stays static and no heartbeat
    follows; input-only growth or an unchanged prior output total does not.

    ABLATION: ignore token_count and the positive rows fail; accept any positive
    appended total and the unchanged-output row fails.
    """
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False, profile_name="codex"
    )
    adapter._stall_grace_s = 0.0

    def token_count(output_tokens, input_tokens):
        return {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    }
                },
            },
        }

    if baseline_output is not None:
        _grow(transcript, (json.dumps(token_count(baseline_output, 20)) + "\n").encode())

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0
            _grow(transcript, (json.dumps(token_count(final_output, 30)) + "\n").encode())
        elif call_n == 3:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None]
    assert (result.status, result.produced_work) == ("timeout", produced_work)


def test_transcript_created_after_being_named_is_work(tmp_path, monkeypatch):
    """`SessionStart` names a transcript that does not exist yet; the CLI creates
    and writes it later and then times out with no further write and a static
    pane. Creation after an absent sample is the CLI's first write, so the
    populated file is movement, not the baseline: `produced_work=True`.

    ABLATION: drop the `seen_absent` arm and the exit-time sample baselines the
    populated file — False."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0
    transcript.unlink()

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0
            transcript.write_bytes(b'{"type":"user"}\n{"type":"assistant"}\n')  # created
        elif call_n == 3:
            clock["t"] += 10_000.0  # deadline; only the exit-time sample sees the file

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.produced_work) == ("timeout", True)


def test_repointed_transcript_rebaselines_instead_of_reading_as_movement(tmp_path, monkeypatch):
    """A later hook event names a DIFFERENT transcript. Its key is compared to
    nothing the tracker measured before: the new file is a fresh baseline, so a
    static second transcript under a static pane is still no work, and the age
    restarts from the re-pointing.

    ABLATION: drop the `idle.path` rebaseline and the second file's key differs
    from the first file's, reading as movement — True."""
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    adapter._stall_grace_s = 0.0
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user","other":true}\n')  # exists, differs, never changes

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 5:
            clock["t"] += 10_000.0

    events = [
        _session_start("3-1-dev-1", str(transcript)),
        None,
        _session_start("3-1-dev-1", str(other)),  # re-pointed on tick 3
    ]
    adapter.watcher = _ScriptedWatcher(events, on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    # ages: none before naming; tick 2's heartbeat is throttled (the clock moves
    # inside wait_for); 30 on the first file; then the re-pointed file's own
    # clock — 0 at the heartbeat that first sampled it, 30 on the next
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None, 30.0, 0.0, 30.0]
    assert (result.status, result.produced_work) == ("timeout", False)


def test_repointed_transcript_write_in_final_interval_is_work(tmp_path, monkeypatch):
    """A new SessionStart names another transcript, which receives model output
    before the next heartbeat. Exit-time sampling must see that write as movement.

    ABLATION: sample only the first named path and the exit sample baselines the
    already populated replacement transcript, leaving produced_work False."""
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    adapter._stall_grace_s = 0.0
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user"}\n')

    def script(call_n):
        if call_n == 2:
            clock["t"] += 10.0  # the new path is named between heartbeats
        elif call_n == 3:
            _grow(other, b'{"type":"assistant","content":"reply"}\n')
            clock["t"] += 10_000.0  # exit before another heartbeat

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript)), _session_start("3-1-dev-1", str(other))],
        on_call=script,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None]
    assert (result.status, result.produced_work) == ("timeout", True)


def test_static_transcript_under_a_static_pane_is_no_work(tmp_path, monkeypatch):
    """The complement: a named transcript that never changes after its first
    sample is not activity — the first sample alone must not prove work."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    adapter._stall_grace_s = 0.0

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.produced_work) == ("timeout", False)


def test_nonzero_usage_under_a_static_pane_is_work(tmp_path, monkeypatch):
    """The budget sampler read a nonzero spend from the transcript: the model
    produced tokens, which is work whatever the (misbound, 0-byte) pane says.
    Enforce mode trips and the grace expires: `over_budget`, `produced_work=True`.

    ABLATION: drop the `usage_seen` latch and this reads False."""
    adapter, clock, _sent = _budget_adapter(tmp_path, monkeypatch)
    _pane_log(adapter, "b-1", 0)  # present and empty: `_log_evidence` is False, not None
    transcript = tmp_path / "t.jsonl"
    _write_claude_transcript(transcript, input_tokens=5000)
    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=_advance_31(clock))
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="enforce", grace_s=50.0)
    )
    assert result.status == "over_budget"
    assert result.stop_seen is False
    assert result.produced_work is True


def test_growth_inside_first_frame_window_alone_is_not_work(tmp_path, monkeypatch):
    """The complement of the row above, isolating ABLATION B from the nudge arm:
    the same growth landing INSIDE FIRST_FRAME_S (no nudge ever sent — the
    session stalls with the nudge budget at zero) is the startup paint and does
    not count."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    log = _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        if call_n == 1:
            clock["t"] += generic.FIRST_FRAME_S - 1.0  # inside the startup window
            _grow(log, b"Reading src/bmad_loop/engine.py ...\n")
        else:
            clock["t"] += 41.0

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=1000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.produced_work) == ("stalled", False)


def test_turn_ended_with_empty_log_is_work(tmp_path, monkeypatch):
    """The hook half: a result-less `Stop` on a session whose pane log never grew
    (a misbound pane sink, #254/#217) still counts — a turn ENDED. The grace then
    expires and the session stalls, carrying `produced_work=True`."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    _pane_log(adapter, "3-1-dev-1", 0)
    clock = _steerable_clock(monkeypatch)

    def script(call_n):
        if call_n == 2:
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher(
        [_stop_event("3-1-dev-1", "sess", str(tmp_path / "t.jsonl"))], on_call=script
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert result.stop_seen is True
    assert result.produced_work is True


def test_no_pane_log_means_unknown_never_blocks(tmp_path):
    """A handle this adapter never launched (every unit fixture; the opencode-http
    transport has no pane at all): `_log_evidence` is None, so the verdict is
    True — exactly `_produced_work`'s "unknown never blocks"."""
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    adapter._window_alive = lambda handle: False
    assert not (adapter.logs_dir / "3-1-dev-1.log").exists()
    adapter.watcher = _ScriptedWatcher([None])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.produced_work) == ("crashed", True)


def test_timeout_with_static_log_is_no_work(tmp_path, monkeypatch):
    """The session clock elapses with the pane unchanged since its first frame:
    `timeout`, `produced_work=False` — the same wall as #727 on a profile whose
    grace is disabled."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0  # no grace: only the deadline can end this
    log = _pane_log(adapter, "3-1-dev-1", 0)

    def script(call_n):
        if call_n == 1:
            clock["mono"] += 1.0
            _grow(log, b"Do you trust the files in this folder?\n" * 50)
        else:
            clock["mono"] += 1000.0

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path, timeout_s=100.0))
    assert (result.status, result.produced_work) == ("timeout", False)


def test_readback_upgrade_to_completed_resets_produced_work(tmp_path, monkeypatch):
    """The flag is scoped to non-completed exits: a dead window whose artifact
    upgrades the crash to `completed` (log over the #261 floor, no Stop, the
    loop's timeline verdict False) carries `produced_work=True`, so a completed
    session-end never gets a no-work stamp.

    ABLATION: pass the loop's verdict through unconditionally and this reads False."""
    adapter, impl = make_dev_adapter(tmp_path, mux=_UnitMux())
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
        "## Auto Run Result\n\nStatus: done\nImplemented.\n"
    )
    _pane_log(adapter, "3-1-dev-1", 5000)
    res = adapter._final(
        _dev_handle(), _dev_spec(tmp_path), "crashed", None, None, produced_work=False
    )
    assert res.status == "completed"
    assert res.produced_work is True
    # the non-completed path keeps the loop's verdict
    kept = adapter._final(
        _dev_handle(),
        _dev_spec(tmp_path),
        "stalled",
        None,
        None,
        accept_result=False,
        produced_work=False,
    )
    assert (kept.status, kept.produced_work) == ("stalled", False)


def test_work_verdict_arms(tmp_path):
    """The predicate in isolation: Stop OR no-log OR activity; a present, static
    log with neither signal is the only False."""
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    handle = _dev_handle()
    assert adapter._work_verdict(handle, stop_seen=False, activity_seen=False) is True  # no log
    _pane_log(adapter, "3-1-dev-1", 5000)  # present, and well over the #261 floor
    assert adapter._work_verdict(handle, stop_seen=False, activity_seen=False) is False
    assert adapter._work_verdict(handle, stop_seen=True, activity_seen=False) is True
    assert adapter._work_verdict(handle, stop_seen=False, activity_seen=True) is True


# ------------------------------- transcript idle detection (#680)
#
# Observability only. The live transcript's (mtime_ns, size) is sampled on the
# heartbeat cadence; `heartbeat.json` carries the age; the journal gets one
# `session-idle` per stretch at the stall-grace crossing and one `session-active`
# when the key moves again. Nothing here nudges, stalls or kills.


class _FakeJournal:
    def __init__(self):
        self.entries: list[dict] = []

    def append(self, kind, **fields):
        self.entries.append({"kind": kind, **fields})


def _session_start(task_id, transcript_path):
    return HookEvent(
        ts=1,
        event="SessionStart",
        task_id=task_id,
        session_id="sess",
        transcript_path=transcript_path,
        path=Path("x"),
    )


def _idle_adapter(tmp_path, monkeypatch, *, grace=60.0, journal=True, profile_name="claude"):
    """Dev adapter with a live pane log that the script keeps repainting (the #680
    spinner: the stall re-arm never fires) and a transcript file the script
    advances on cue. Heartbeats are captured in order."""
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, profile_name=profile_name, mux=mux)
    adapter._stall_grace_s = grace
    adapter._idle_threshold_s = grace  # the same knob, read from policy in production
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    if journal:
        adapter.journal = _FakeJournal()
    log = _pane_log(adapter, "3-1-dev-1", 0)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    clock = _steerable_clock(monkeypatch)
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)
    return adapter, mux, log, transcript, clock, heartbeats


def test_idle_stretch_journals_one_pair_and_stamps_heartbeat(tmp_path, monkeypatch):
    """A transcript still for >= the grace while the pane keeps repainting: exactly
    one `session-idle` at the crossing (age >= threshold, `since_ts` = the wall
    time of the last change), `transcript_idle_s` climbing on every heartbeat, one
    `session-active` with the stretch's length when the transcript moves, and a
    fresh pair for a later stretch. The session is neither nudged nor stalled.

    ABLATION D: drop the `open_since` latch and tick 6 emits a second
    `session-idle` for the same stretch."""
    adapter, mux, log, transcript, clock, heartbeats = _idle_adapter(tmp_path, monkeypatch)
    # A REAL journal here (the other idle rows use `_FakeJournal`), so the
    # `append(kind, **fields)` signature the adapter relies on is pinned against
    # `bmad_loop.journal.Journal` itself, read back through `entries()`.
    adapter.journal = Journal(tmp_path / "journal-run")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # one heartbeat per tick
            _grow(log, "\r⠋ Thinking…".encode())  # the spinner keeps the pane alive
        if call_n == 6:
            _grow(transcript, b'{"type":"assistant"}\n')  # the stretch ends
        if call_n == 10:
            clock["t"] += 10_000.0  # past spec.timeout_s: end the loop

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "timeout"  # the idle stretch itself ended nothing
    assert mux.sent == []  # never nudged
    # heartbeat 1 predates the transcript; the baseline is taken the moment the
    # SessionStart names it (mono 1000, inside tick 1), so heartbeat 2 already
    # reads 30 s; the age climbs; the move resets it; the second stretch climbs
    # to its own crossing
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [
        None,
        30.0,
        60.0,
        90.0,
        120.0,
        0.0,
        30.0,
        60.0,
        90.0,
    ]
    entries = adapter.journal.entries()
    kinds = [e["kind"] for e in entries]
    assert kinds == ["session-idle", "session-active", "session-idle"]
    first, active, second = entries
    assert all(isinstance(e.pop("ts"), float) for e in entries)  # Journal's own stamp
    assert first == {
        "kind": "session-idle",
        "task_id": "3-1-dev-1",
        "idle_s": 60.0,
        "since_ts": 5000.0,  # wall time the transcript was first named (mono 1000)
        "threshold_s": 60.0,
        "in_tool": "none",  # claude-jsonl: the transcript holds no open tool call
    }
    assert active == {"kind": "session-active", "task_id": "3-1-dev-1", "idle_s": 150.0}
    assert second["since_ts"] == 5150.0  # the move at mono 1150 started the new stretch
    assert second["idle_s"] == 60.0


def test_idle_stretch_ending_in_the_final_interval_is_closed_at_exit(tmp_path, monkeypatch):
    """An open idle stretch whose transcript moves after the last heartbeat, with
    the deadline elapsing before another: the exit-time sample closes it, so the
    journal reads `session-idle` then `session-active` ahead of the engine's
    `session-end` rather than a stretch that never recovered.

    ABLATION: replace the exit-time `_sample_transcript_idle` with a bare key
    compare and the `session-active` is missing."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n >= 2:
            _grow(log, "\r⠋".encode())  # the spinner keeps the pane alive throughout
        if 2 <= call_n <= 4:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # ages 30, 60 (crossing), 90
        if call_n == 5:
            clock["t"] += 10.0  # inside the final interval: no heartbeat fires
            _grow(transcript, b'{"type":"assistant"}\n')
        if call_n == 6:
            clock["t"] += 10_000.0  # deadline next tick, still no heartbeat first

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert [e["kind"] for e in adapter.journal.entries] == ["session-idle", "session-active"]
    assert result.produced_work is True  # the same write is the #727 latch


def test_plain_adapter_honours_the_idle_threshold_from_policy(tmp_path, monkeypatch):
    """The plain `GenericAdapter` — what `runsetup.make_adapters` builds for the
    sweep's triage role — arms no stall timer (`_stall_grace_s` stays 0), yet the
    idle notice must still fire at `limits.dev_stall_grace_s` (600 by default):
    the threshold is read from policy, not from the stall knob.

    ABLATION: gate the notice on `_stall_grace_s` instead and this emits nothing."""
    adapter, clock, _sent = _budget_adapter(tmp_path, monkeypatch)
    assert adapter._stall_grace_s == 0.0 and adapter._idle_threshold_s == 600.0
    adapter.journal = _FakeJournal()
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += 300.0  # heartbeats at ages 300 and 600 (the crossing)
            clock["wall"] += 300.0
        if call_n == 4:
            clock["t"] += 100_000.0  # past the deadline

    adapter.watcher = _ScriptedWatcher([_start_event(transcript)], on_call=script)
    result = adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="off", timeout_s=5000.0)
    )
    assert result.status == "timeout"
    kinds = [e["kind"] for e in adapter.journal.entries]
    assert kinds == ["session-idle"]
    assert adapter.journal.entries[0]["threshold_s"] == 600.0


def test_idle_stretch_is_closed_on_a_completing_stop(tmp_path, monkeypatch):
    """The successful Stop is the one exit that bypasses `produced_work()`: an
    open idle stretch whose transcript moved inside the final interval is still
    closed before the `completed` return, so the journal reads
    `session-idle`, `session-active` ahead of `session-end`.

    ABLATION: drop the sample before the `completed` return — the
    `session-active` is missing."""
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    impl = tmp_path / "impl"  # `make_dev_adapter`'s implementation-artifacts dir

    def script(call_n):
        if call_n >= 2:
            _grow(log, "\r⠋".encode())
        if 2 <= call_n <= 4:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # ages 30, 60 (crossing), 90
        if call_n == 5:
            clock["t"] += 10.0  # inside the final interval: no heartbeat fires
            _grow(transcript, b'{"type":"assistant"}\n')
            # the turn ends with its spec flipped to done: the dev adapter
            # synthesizes the result from it
            (impl / "spec-3-1-foo.md").write_text(
                "---\nstatus: done\nbaseline_revision: abc123\n---\n\n## Auto Run Result\n\nStatus: done\n"
            )

    adapter.watcher = _ScriptedWatcher(
        [
            _session_start("3-1-dev-1", str(transcript)),
            None,
            None,
            None,
            _stop_event("3-1-dev-1", "sess", str(transcript)),
        ],
        on_call=script,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "completed"
    assert [e["kind"] for e in adapter.journal.entries] == ["session-idle", "session-active"]


def test_repointing_the_transcript_closes_an_open_idle_stretch(tmp_path, monkeypatch):
    """A hook event re-points the transcript while a stretch is open on the old
    one: the rebaseline closes that stretch with a `session-active`, since the
    new file can never close it and the TUI would otherwise keep reading the old
    `session-idle`.

    ABLATION: drop the `session-active` inside the rebaseline — the journal ends
    on an open `session-idle`."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user","other":true}\n')

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 6:
            clock["t"] += 10_000.0

    # tick 1 names the transcript; the stretch opens at age 60; tick 4's event
    # re-points to `other`
    events = [
        _session_start("3-1-dev-1", str(transcript)),
        None,
        None,
        _session_start("3-1-dev-1", str(other)),
    ]
    adapter.watcher = _ScriptedWatcher(events, on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    entries = adapter.journal.entries
    # the old file's stretch is closed at the re-point; the new file then runs its
    # own clock from a fresh baseline and crosses on the final (jumped) sample
    assert [e["kind"] for e in entries] == ["session-idle", "session-active", "session-idle"]
    assert entries[2]["since_ts"] > entries[0]["since_ts"]


def test_idle_events_need_a_positive_grace(tmp_path, monkeypatch):
    """`dev_stall_grace_s = 0` disables the events (no new knob); the heartbeat
    still stamps the age.

    ABLATION D: drop the `_stall_grace_s > 0` guard and `idle_s >= 0` fires on the
    first sample."""
    adapter, _, log, transcript, clock, heartbeats = _idle_adapter(tmp_path, monkeypatch, grace=0.0)

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)

    assert adapter.journal.entries == []
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None, 30.0, 60.0, 90.0, 120.0, 150.0]


def test_idle_events_need_an_attached_journal(tmp_path, monkeypatch):
    """No journal attached (`resolve.run_session`, `probe`, fixtures): no events,
    no error; the heartbeat still carries the age.

    ABLATION D: drop the `journal is None` guard and this raises on `None.append`."""
    adapter, _, log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    assert adapter.journal is None

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert heartbeats[-1]["transcript_idle_s"] == 150.0


def test_idle_age_is_null_without_a_transcript(tmp_path, monkeypatch):
    """No hook event ever names a transcript: nothing to sample, `null` on every
    heartbeat, no events."""
    adapter, _, log, _transcript, clock, heartbeats = _idle_adapter(tmp_path, monkeypatch)

    def script(call_n):
        clock["t"] += generic.HEARTBEAT_INTERVAL_S
        _grow(log, "\r⠋".encode())
        if call_n == 4:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert heartbeats and all(hb["transcript_idle_s"] is None for hb in heartbeats)
    assert adapter.journal.entries == []


def test_unreadable_transcript_stat_skips_the_sample(tmp_path, monkeypatch):
    """A transcript the hook named but that does not exist yet (or is mid-rename):
    the stat raises, the key is None, the tick is skipped and the loop goes on.
    When the file appears the clock starts from THAT sample."""
    # grace far above the timeline, so the exit-time sample after the final clock
    # jump cannot open a stretch: this row is about the None-key skip only
    adapter, _, log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, grace=100_000.0
    )
    transcript.unlink()
    assert generic.GenericAdapter._transcript_activity_key(str(transcript)) is None

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 4:
            transcript.write_bytes(b"{}\n")  # appears before heartbeat 4
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None, None, None, 0.0, 30.0]
    assert adapter.journal.entries == []


def test_idle_journal_write_failure_is_swallowed(tmp_path, monkeypatch):
    """An unwritable journal is observability, never a reason to end a session
    that is, by this very evidence, alive."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)

    class _Broken:
        def append(self, kind, **fields):
            raise OSError("disk full")

    adapter.journal = _Broken()

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 6:
            _grow(transcript, b"{}\n")
        if call_n == 8:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"


def test_idle_journal_retries_transient_event_failures(tmp_path, monkeypatch):
    """A failed append cannot consume either boundary of an idle stretch.

    ABLATION: latch open_since before the idle append, or clear the active
    pending state after its failed append, and one of the two events is lost.
    """
    adapter, _ = make_dev_adapter(tmp_path, mux=_UnitMux())
    adapter._idle_threshold_s = 60.0
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    idle = generic._IdleTracker()

    class _FailOncePerKind:
        def __init__(self):
            self.entries: list[dict] = []
            self.failed: set[str] = set()

        def append(self, kind, **fields):
            if kind not in self.failed:
                self.failed.add(kind)
                raise OSError("temporary journal failure")
            self.entries.append({"kind": kind, **fields})

    journal = _FailOncePerKind()
    adapter.journal = journal
    clock = _steerable_clock(monkeypatch)
    adapter._sample_transcript_idle("3-1-dev-1", str(transcript), idle, clock["t"])
    clock["t"] += 60.0
    adapter._sample_transcript_idle("3-1-dev-1", str(transcript), idle, clock["t"])
    assert journal.entries == []
    clock["t"] += 30.0
    adapter._sample_transcript_idle("3-1-dev-1", str(transcript), idle, clock["t"])
    assert [entry["kind"] for entry in journal.entries] == ["session-idle"]
    _grow(transcript, b'{"type":"assistant"}\n')
    clock["t"] += 10.0
    adapter._sample_transcript_idle("3-1-dev-1", str(transcript), idle, clock["t"])
    assert [entry["kind"] for entry in journal.entries] == ["session-idle"]
    clock["t"] += 30.0
    adapter._sample_transcript_idle("3-1-dev-1", str(transcript), idle, clock["t"])
    assert [entry["kind"] for entry in journal.entries] == ["session-idle", "session-active"]


# ------------------------------------------------- idle notice: subagent tree
# A parent blocked on a foreground subagent writes nothing to its own
# transcript; the profile's subagent tree (claude: `<stem>/subagents`, walked
# recursively and stat-only) keeps the idle clock moving. Its key is separate
# from `idle.last_key`, which stays the parent's #727 scan offset.


def _subagent_file(transcript: Path, rel: str, payload: bytes = b'{"type":"user"}\n') -> Path:
    """A subagent transcript at `<transcript stem>/subagents/<rel>` — the tree
    claude's derived `subagent_transcript_dir` names."""
    path = transcript.parent / transcript.stem / "subagents" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


@pytest.mark.parametrize(
    "rel",
    ["agent-a.jsonl", "workflows/wf_x/agent-b.jsonl"],
    ids=["direct", "workflow"],
)
def test_subagent_writes_keep_a_static_parent_active(tmp_path, monkeypatch, rel):
    """The parent transcript never moves while a subagent's transcript grows on
    every heartbeat — directly under `subagents/` or nested in a workflow dir:
    the session is active throughout, so no `session-idle` and every age after
    the naming heartbeat is 0.

    ABLATION: drop `or sub_moved` and both rows open a stretch; stop descending
    into subdirectories and the workflow row does."""
    adapter, mux, log, transcript, clock, heartbeats = _idle_adapter(tmp_path, monkeypatch)
    agent = _subagent_file(transcript, rel)

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
            _grow(agent, b'{"type":"assistant"}\n')
        if call_n == 8:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert result.status == "timeout"
    assert mux.sent == []
    assert adapter.journal.entries == []
    assert heartbeats[0]["transcript_idle_s"] is None  # predates the naming
    ages = [hb["transcript_idle_s"] for hb in heartbeats[1:]]
    assert len(ages) >= 5 and all(age == 0.0 for age in ages), ages


def test_subagent_tree_appearing_mid_run_closes_the_stretch(tmp_path, monkeypatch):
    """No tree when the parent goes quiet, so the stretch opens at the grace
    crossing; the first subagent then creates the tree, which reads as movement
    from an absent tree's (0, 0, 0): one `session-active` carrying the
    stretch's full length.

    ABLATION: drop `or sub_moved` and the `session-active` is missing."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    agent = None

    def script(call_n):
        nonlocal agent
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # ages 30, 60 (crossing), 90
            _grow(log, "\r⠋".encode())
        if call_n == 5:
            agent = _subagent_file(transcript, "agent-a.jsonl")  # heartbeat 5: 120 s
        if call_n > 5:
            _grow(agent, b'{"type":"assistant"}\n')  # keeps working to the end
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle", "session-active"]
    assert entries[0]["since_ts"] == 5000.0
    assert entries[1]["idle_s"] == 120.0  # the stretch: naming (mono 1000) to mono 1120


def test_silent_subagent_tree_still_opens_one_idle_stretch(tmp_path, monkeypatch):
    """A subagent tree that exists but sits as still as the parent is no
    activity: its first walk is a baseline, not a change, so exactly one
    `session-idle` opens at the grace crossing.

    ABLATION: count every walk as movement (`sub_moved = sub is not None`) and
    no stretch ever opens."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _subagent_file(transcript, "agent-a.jsonl")
    _subagent_file(transcript, "workflows/wf_x/agent-b.jsonl")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle"]
    assert entries[0]["since_ts"] == 5000.0


def _faulting_tree_key(monkeypatch, fail_roots: dict[Path, int]):
    """Patch the module-level `_subagent_tree_key` (never `generic.os`, the global
    module) to raise PermissionError for the next N walks of each named root."""
    real = generic._subagent_tree_key
    calls: list[Path] = []

    def key(root):
        calls.append(root)
        if fail_roots.get(root, 0) > 0:
            fail_roots[root] -= 1
            raise PermissionError(13, "Permission denied")
        return real(root)

    monkeypatch.setattr(generic, "_subagent_tree_key", key)
    return calls


def test_repointed_transcript_rebaselines_the_subagent_tree(tmp_path, monkeypatch):
    """A hook event re-points the transcript to one with its own, different,
    static tree, and the walks of that tree fault on the re-pointing tick. The
    first clean walk must be the new tree's baseline — never compared with the
    OLD tree's key — so the static session reads idle from the re-pointing.

    ABLATION: drop `idle.sub_key = None` from the rebaseline and the recovered
    walk differs from the old tree's key, resetting the age to 0."""
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    adapter._stall_grace_s = 0.0
    _subagent_file(transcript, "agent-a.jsonl")
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user","other":true}\n')
    _subagent_file(other, "agent-x.jsonl", b'{"type":"user","a":"longer payload"}\n')
    # both walks of the re-pointing tick fault: its hook-event sample and its
    # heartbeat sample
    calls = _faulting_tree_key(monkeypatch, {tmp_path / "other" / "subagents": 2})

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 6:
            clock["t"] += 10_000.0

    events = [
        _session_start("3-1-dev-1", str(transcript)),
        None,
        _session_start("3-1-dev-1", str(other)),  # re-pointed on tick 3
    ]
    adapter.watcher = _ScriptedWatcher(events, on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert tmp_path / "other" / "subagents" in calls
    # the re-pointed file's own clock: 0 at the heartbeat that first sampled it
    # (its tree walk faulted), then climbing through the recovered walk
    assert [hb["transcript_idle_s"] for hb in heartbeats] == [None, 30.0, 0.0, 30.0, 60.0]
    assert (result.status, result.produced_work) == ("timeout", False)


def test_subagent_growth_is_not_transcript_work(tmp_path, monkeypatch):
    """A growing subagent tree under a static pane and a static parent keeps the
    idle clock moving but is not #727 work: the parent's `last_key` never moved,
    so the assistant-activity scan never runs and `produced_work` stays False.

    ABLATION: fold the subagent change into `idle.last_key` and the scan runs on
    credited bytes."""
    adapter, _, _log, transcript, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, journal=False
    )
    adapter._stall_grace_s = 0.0
    agent = _subagent_file(transcript, "agent-a.jsonl")
    scans: list[tuple[str, int]] = []

    def scan(path, since_size):
        scans.append((path, since_size))
        return True

    adapter._transcript_has_assistant_activity = scan

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(agent, b'{"type":"assistant"}\n')
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert all(hb["transcript_idle_s"] == 0.0 for hb in heartbeats[1:])  # active
    assert scans == []
    assert (result.status, result.produced_work) == ("timeout", False)


def test_subagent_scan_failure_is_crumbed_once_and_degrades_to_the_parent(tmp_path, monkeypatch):
    """A tree walk that raises degrades the tick to the parent alone — the
    pre-subagent behaviour — so a silent parent still opens its stretch on time.
    The streak is crumbed at its transitions only: one `subagent-scan-failed`
    (`path`, `error`) at failure 1 and one `subagent-scan-recovered`
    (`failures`) at the first clean walk, which is a baseline (the faulted
    baseline walk left no key to compare against), not movement.

    ABLATION: swallow the fault into (0, 0, 0) and neither crumb is written;
    drop the `idle.sub_key is not None` guard and the recovered walk reads as
    movement, moving `since_ts`."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _subagent_file(transcript, "agent-a.jsonl")
    root = tmp_path / "transcript" / "subagents"
    calls = _faulting_tree_key(monkeypatch, {root: 2})

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)

    assert len(calls) > 3  # the streak closed before the session ended
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle"]
    assert entries[0]["since_ts"] == 5000.0
    (failed,) = _lifecycle_events(adapter, "subagent-scan-failed")
    assert failed["path"] == str(root)
    assert failed["error"] == "PermissionError: [Errno 13] Permission denied"
    (recovered,) = _lifecycle_events(adapter, "subagent-scan-recovered")
    assert recovered["failures"] == 2


def test_subagent_failure_streak_survives_a_repoint(tmp_path, monkeypatch):
    """A streak open when a hook event re-points the transcript still gets its
    recovery crumb from the new tree's first clean walk: the rebaseline resets
    the key, never the streak.

    ABLATION: reset `sub_scan_failures` in the rebaseline and the recovery crumb
    is lost."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch, journal=False)
    _subagent_file(transcript, "agent-a.jsonl")
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user"}\n')
    _faulting_tree_key(monkeypatch, {tmp_path / "transcript" / "subagents": 99})

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 6:
            clock["t"] += 10_000.0

    events = [
        _session_start("3-1-dev-1", str(transcript)),
        None,
        _session_start("3-1-dev-1", str(other)),  # re-pointed on tick 3
    ]
    adapter.watcher = _ScriptedWatcher(events, on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    (failed,) = _lifecycle_events(adapter, "subagent-scan-failed")
    assert failed["path"] == str(tmp_path / "transcript" / "subagents")
    (recovered,) = _lifecycle_events(adapter, "subagent-scan-recovered")
    assert recovered["failures"] == 2  # ticks 1 and 2 on the first tree


@pytest.mark.parametrize("profile_name", ["gemini", "codex", "copilot"])
def test_subagent_fold_is_off_without_a_declared_layout(tmp_path, monkeypatch, profile_name):
    """Profiles whose usage parser derives no tree, and that declare none, keep
    the parent-only idle clock: a growing `<stem>/subagents/` file beside their
    transcript is not watched, so the silent parent opens its stretch, and no
    walk ever runs (no `subagent-scan-*` crumb).

    ABLATION: hard-code claude's `{stem}/subagents` root and no stretch opens."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(
        tmp_path, monkeypatch, profile_name=profile_name
    )
    assert adapter.profile.subagent_transcript_root == ""
    agent = _subagent_file(transcript, "agent.jsonl")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
            _grow(agent, b'{"type":"assistant"}\n')
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert [e["kind"] for e in adapter.journal.entries] == ["session-idle"]
    crumbs = [ln["event"] for ln in _lifecycle_lines(adapter, "3-1-dev-1")]
    assert not [c for c in crumbs if c.startswith("subagent-scan-")]


def test_declared_subagent_dir_folds_under_usage_parser_none(tmp_path, monkeypatch):
    """The field, not the usage parser, gates the fold: a profile that reads no
    usage but declares a tree has its writes counted.

    ABLATION: resolve the root from usage_parser alone and the stretch opens."""
    adapter, _, log, transcript, clock, heartbeats = _idle_adapter(tmp_path, monkeypatch)
    adapter.profile = dataclasses.replace(
        adapter.profile, usage_parser="none", subagent_transcript_dir="{stem}/subagents"
    )
    agent = _subagent_file(transcript, "agent-a.jsonl")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
            _grow(agent, b'{"type":"assistant"}\n')
        if call_n == 7:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert adapter.journal.entries == []
    assert all(hb["transcript_idle_s"] == 0.0 for hb in heartbeats[1:])


def test_subagent_activity_in_the_final_interval_closes_the_stretch(tmp_path, monkeypatch):
    """An open stretch whose subagent tree moves after the last heartbeat, with
    the deadline elapsing before another: the exit-time sample walks the tree
    too, so the journal reads `session-idle` then `session-active`.

    ABLATION: drop `or sub_moved` and the `session-active` is missing."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    agent = _subagent_file(transcript, "agent-a.jsonl")

    def script(call_n):
        if call_n >= 2:
            _grow(log, "\r⠋".encode())
        if 2 <= call_n <= 4:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # ages 30, 60 (crossing), 90
        if call_n == 5:
            clock["t"] += 10.0  # inside the final interval: no heartbeat fires
            _grow(agent, b'{"type":"assistant"}\n')
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert [e["kind"] for e in adapter.journal.entries] == ["session-idle", "session-active"]


# DW-548: agy runs a foreground subagent as a SIBLING conversation and writes
# nothing to the parent's folder meanwhile; the children the parent lists
# through its spawn marker are walked like the subagent tree.


def _agy_idle_run(tmp_path, monkeypatch, *, session_ids=("agy-parent",), on_call=None):
    """An antigravity idle adapter over `_agy_brain`'s store, named by the
    parent's `fullyIdle: false` yield Stops, one per tick from tick 1 with the
    ids in `session_ids` (agy's only id-bearing event), with the pane
    repainting from tick 2. The child's transcript grows
    from tick 2 unless `on_call` replaces that; the loop ends on tick 7.
    Returns (adapter, heartbeats, brain)."""
    adapter, _, log, _t, clock, heartbeats = _idle_adapter(
        tmp_path, monkeypatch, profile_name="antigravity"
    )
    assert adapter.profile.subagent_transcript_root == ""  # children only
    parent_t, child_t = _agy_brain(tmp_path)

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
            if on_call is None:
                _grow(Path(child_t), b'{"step_index":1}\n')
        if on_call is not None:
            on_call(call_n)
        if call_n == 7:
            clock["t"] += 10_000.0

    stops = [_agy_stop(sid, parent_t, False) for sid in session_ids]
    adapter.watcher = _ScriptedWatcher(stops, on_call=script)
    return adapter, heartbeats, tmp_path / "brain"


def test_spawned_child_activity_keeps_a_silent_agy_parent_active(tmp_path, monkeypatch):
    """The parent's transcript sits still while the child it listed through the
    spawn marker keeps writing: the idle clock reads the child's writes, so no
    stretch opens.

    ABLATION, performed: drop the `_spawned_children` roots from
    `_sample_subagent_tree` and a `session-idle` opens."""
    adapter, heartbeats, _ = _agy_idle_run(tmp_path, monkeypatch)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert adapter.journal.entries == []
    assert all(hb["transcript_idle_s"] == 0.0 for hb in heartbeats[1:])
    crumbs = [ln["event"] for ln in _lifecycle_lines(adapter, "3-1-dev-1")]
    assert not [c for c in crumbs if c.startswith("subagent-scan-")]


@pytest.mark.parametrize("case", ["no-marker-key", "no-marker-file", "unjudged"])
def test_spawned_child_is_not_watched_without_a_listing(tmp_path, monkeypatch, case):
    """The same growing child is no activity when the parent does not list it:
    a profile without `subagent_spawn_marker` (unchanged behaviour), a parent
    folder holding no marker, or a Stop whose id names no ancestor folder of its
    transcript (the parent's folder cannot be judged, so no child is guessed).
    The silent parent opens its stretch at the grace crossing."""
    adapter, _, brain = _agy_idle_run(
        tmp_path, monkeypatch, session_ids=("elsewhere" if case == "unjudged" else "agy-parent",)
    )
    if case == "no-marker-key":
        adapter.profile = dataclasses.replace(adapter.profile, subagent_spawn_marker=None)
    elif case == "no-marker-file":
        (brain / "agy-parent" / _AGY_MARKER.format(session_id="agy-child")).unlink()
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle"]
    assert entries[0]["since_ts"] == 5000.0
    crumbs = [ln["event"] for ln in _lifecycle_lines(adapter, "3-1-dev-1")]
    assert not [c for c in crumbs if c.startswith("subagent-scan-")]


def test_spawned_child_appearing_mid_run_closes_the_stretch(tmp_path, monkeypatch):
    """No child is listed when the parent goes quiet, so the stretch opens at
    the grace crossing; the spawn then writes the marker and the child's
    transcript, which reads as movement from the empty children's (0, 0, 0):
    one `session-active` carrying the stretch's full length.

    ABLATION: drop `or sub_moved` and the `session-active` is missing."""
    marker = tmp_path / "brain" / "agy-parent" / _AGY_MARKER.format(session_id="agy-child")
    child_dir = tmp_path / "brain" / "agy-child"
    stash = tmp_path / "stash"

    def script(call_n):
        if call_n == 1:  # the store before the spawn: the parent alone
            stash.mkdir()
            marker.rename(stash / "marker.json")
            child_dir.rename(stash / "agy-child")
        if call_n == 5:  # heartbeat 5: 120 s
            (stash / "marker.json").rename(marker)
            (stash / "agy-child").rename(child_dir)
        if call_n > 5:
            _grow(child_dir / ".system_generated/logs/transcript_full.jsonl", b"{}\n")

    adapter, _, _ = _agy_idle_run(tmp_path, monkeypatch, on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle", "session-active"]
    assert entries[0]["since_ts"] == 5000.0
    assert entries[1]["idle_s"] == 120.0


def _agy_stall_run(tmp_path, monkeypatch, stops, on_call):
    """An antigravity dev adapter with the stall armed (grace 60 s, no wake
    nudges), a silent pane, and one heartbeat per tick: the clock advances one
    `HEARTBEAT_INTERVAL_S` (30 s) on every call from call 2, before `on_call`.
    Returns (adapter, parent transcript, child transcript)."""
    adapter, _, _log, _t, clock, _ = _idle_adapter(
        tmp_path, monkeypatch, grace=60.0, profile_name="antigravity"
    )
    parent_t, child_t = _agy_brain(tmp_path)

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        on_call(call_n, child_t)

    adapter.watcher = _ScriptedWatcher(stops(parent_t), on_call=script)
    return adapter, parent_t, child_t


def test_listed_child_activity_keeps_the_dev_stall_grace_open(tmp_path, monkeypatch):
    """DW-607: a silent agy parent blocked on its foreground child — pane and
    parent transcript still — while the listed child writes past several graces.
    The child's writes re-arm the stall grace like pane growth: no stall while
    it grows, then a stall once it has been quiet for a full grace.

    Timeline (grace 60 s, 30 s/tick): the child grows on calls 2-5; the sample
    each heartbeat takes reflects the previous call's growth, so the grace
    re-arms on calls 3-6, last at t=1150 -> due 1210 = call 8.

    Ablation, performed: drop `sub_moved` from the stall re-arm and this
    fails — the launch-armed grace stalls on call 3 (t=1060)."""

    def grow(call_n, child_t):
        if 2 <= call_n <= 5:
            _grow(Path(child_t), b'{"step_index":1}\n')

    adapter, _, _ = _agy_stall_run(
        tmp_path,
        monkeypatch,
        lambda parent_t: [_agy_stop("agy-parent", parent_t, False)],
        grow,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 8
    assert adapter.mux.sent == []  # silent re-arm: nothing typed
    crumbs = [ln["event"] for ln in _lifecycle_lines(adapter, "3-1-dev-1")]
    assert not [c for c in crumbs if c.startswith("subagent-scan-")]


def _agy_grandchild(tmp_path, child="agy-child", grandchild="agy-grandchild"):
    """A conversation ``child`` spawned: its folder beside the others, listed
    by the marker ``child`` wrote. Returns its transcript path."""
    brain = tmp_path / "brain"
    logs = brain / grandchild / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text("")
    marker = brain / child / _AGY_MARKER.format(session_id=grandchild)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}")
    return logs / "transcript_full.jsonl"


def test_spawned_descendants_walks_the_marker_tree_once_per_folder(tmp_path):
    """Children, then theirs; a marker cycle back to the parent or to a folder
    already listed is not walked again."""
    _agy_brain(tmp_path)
    _agy_grandchild(tmp_path)
    brain = tmp_path / "brain"
    for back in ("agy-parent", "agy-child"):
        (brain / "agy-grandchild" / _AGY_MARKER.format(session_id=back)).parent.mkdir(
            parents=True, exist_ok=True
        )
        (brain / "agy-grandchild" / _AGY_MARKER.format(session_id=back)).write_text("{}")
    found = generic._spawned_descendants(_AGY_MARKER, brain / "agy-parent")
    assert found == [brain / "agy-child", brain / "agy-grandchild"]


def test_grandchild_activity_keeps_the_dev_stall_grace_open(tmp_path, monkeypatch):
    """A silent agy parent waits on its child, which waits on its own
    foreground subagent: only the grandchild writes. Its writes re-arm the
    grace as a child's do (same timeline as the child test: growth on calls
    2-5, stall on call 8).

    Ablation, performed: walk only the parent's own markers
    (`_spawned_children` in `_sample_subagent_tree`) and this fails — the
    launch-armed grace stalls on call 3."""
    grandchild_t = _agy_grandchild(tmp_path)

    def grow(call_n, child_t):
        if 2 <= call_n <= 5:
            _grow(grandchild_t, b'{"step_index":1}\n')

    adapter, _, _ = _agy_stall_run(
        tmp_path,
        monkeypatch,
        lambda parent_t: [_agy_stop("agy-parent", parent_t, False)],
        grow,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 8
    assert adapter.mux.sent == []


def test_a_child_key_first_seen_does_not_rearm_the_dev_stall(tmp_path, monkeypatch):
    """DW-607: the child key first appearing (None -> a value: the parent's
    folder becomes judgeable once a Stop names its id) is a baseline, not
    activity. The id-less yield leaves nothing to watch; the parent's yield on
    call 2 names it; the next heartbeat's sample is the first child key, read
    on call 3 exactly as the launch-armed grace (t=1060) falls due.

    Ablation, performed: drop `last_sub_activity is not None` from `sub_moved`
    and this fails — the first key re-arms the grace past call 3."""
    adapter, _, _ = _agy_stall_run(
        tmp_path,
        monkeypatch,
        lambda parent_t: [
            _agy_stop(None, parent_t, False),
            _agy_stop("agy-parent", parent_t, False),
        ],
        lambda call_n, child_t: None,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 3


def test_a_failing_child_scan_does_not_rearm_the_dev_stall(tmp_path, monkeypatch):
    """DW-607: a marker listing that raises is no evidence of child activity.
    The sampler keeps its last good key (here none), so the growing child
    cannot re-arm the grace: the launch-armed grace stalls on call 3 as for a
    parent with no children, and the fault is crumbed once.

    ABLATION: read a failed scan as movement (re-arm whenever
    `_sample_subagent_tree` returns None) and the stall slips past call 3."""

    def denied(template, conversation):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(generic, "_spawned_children", denied)

    def grow(call_n, child_t):
        if call_n >= 2:
            _grow(Path(child_t), b'{"step_index":1}\n')

    adapter, _, _ = _agy_stall_run(
        tmp_path,
        monkeypatch,
        lambda parent_t: [_agy_stop("agy-parent", parent_t, False)],
        grow,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 3
    assert len(_lifecycle_events(adapter, "subagent-scan-failed")) == 1


def test_a_store_folder_stat_fault_admits_the_stop_and_crumbs_once(tmp_path, monkeypatch):
    """DW-608: under the bounded scan, a fault statting a candidate folder for
    its mtime is never read as "old" or "absent": the Stop is admitted as
    before and the fault is journaled once as `subagent-marker-unreadable`."""
    adapter, impl = make_dev_adapter(tmp_path, profile_name="antigravity")
    _, child_t = _agy_child_run(tmp_path, adapter, impl)
    parent = tmp_path / "brain" / "agy-parent"
    real_stat = os.stat

    def faulty(path, *args, **kwargs):
        if os.fspath(path) == str(parent):
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(generic.os, "stat", faulty)
    # launched_ns=0 keeps the pre-written spec fresh; the bounded scan still
    # stats each folder's mtime before comparing it with the (negative) floor.
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))

    assert result.status == "completed"
    assert result.session_id == "agy-child"  # admitted: the fault judged nothing
    (crumb,) = _lifecycle_events(adapter, "subagent-marker-unreadable")
    assert crumb["error"].startswith("PermissionError")
    assert _lifecycle_events(adapter, "subagent-stop-ignored") == []


def test_a_judged_children_flip_does_not_rearm_the_dev_stall(tmp_path, monkeypatch):
    """DW-607: the sampler rebaselines the child key when what it covers
    changes, and writes the new key in the same call, so the wait loop sees
    one non-None key change straight to another. A tree+marker profile named
    first by an id-less yield (tree only) and then, on call 3, by the parent's
    yield (tree + the static child): the call-4 heartbeat's key covers more,
    which is no activity, so the launch-armed grace (t=1060) stalls on call 4.

    Ablation, performed: drop the `sub_judged == idle.sub_children_judged`
    check and this fails — the flip re-arms the grace, stalling on call 6."""
    adapter, parent_t, _ = _agy_stall_run(
        tmp_path,
        monkeypatch,
        lambda parent_t: [
            _agy_stop(None, parent_t, False),
            None,
            _agy_stop("agy-parent", parent_t, False),
        ],
        lambda call_n, child_t: None,
    )
    adapter.profile = dataclasses.replace(
        adapter.profile, subagent_transcript_dir="{stem}/subagents"
    )
    _subagent_file(Path(parent_t), "agent-a.jsonl")
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 4


def test_claude_subagent_tree_activity_keeps_the_dev_stall_grace_open(tmp_path, monkeypatch):
    """DW-607 on claude's derived `subagent_transcript_dir`: a parent whose pane
    and transcript are still while a subagent transcript grows past several
    graces. The tree's writes re-arm the grace (same timeline as the agy
    child test: growth on calls 2-5, stall on call 8).

    Ablation, performed: drop `sub_moved` from the stall re-arm and this
    fails — the launch-armed grace stalls on call 3."""
    adapter, _, _log, transcript, clock, _ = _idle_adapter(
        tmp_path, monkeypatch, grace=60.0, profile_name="claude"
    )
    agent = _subagent_file(transcript, "agent-a.jsonl")

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if 2 <= call_n <= 5:
            _grow(agent, b'{"type":"assistant"}\n')

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 8
    assert adapter.mux.sent == []


def test_a_repoint_to_another_subagent_tree_does_not_rearm_the_dev_stall(tmp_path, monkeypatch):
    """The stall re-arm records the old tree's child key when pane growth
    re-arms the grace on call 3 (t=1060, due 1120); a hook event then re-points
    the transcript, on call 4, to one whose static subagent tree walks cleanly
    to a different key. That key was sampled on another path, so the change is
    the sampler's rebaseline, not activity: the grace stalls on call 5.

    Ablation, performed: drop the `sub_path == idle.path` check from
    `sub_moved` and this fails — the repoint re-arms the grace, stalling on
    call 7."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(
        tmp_path, monkeypatch, grace=60.0, profile_name="claude"
    )
    _subagent_file(transcript, "agent-a.jsonl")
    other = tmp_path / "other.jsonl"
    other.write_bytes(b'{"type":"user","other":true}\n')
    _subagent_file(other, "agent-x.jsonl", b'{"type":"user","a":"longer payload"}\n')

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == 3:
            _grow(log, b"repaint\n")

    adapter.watcher = _ScriptedWatcher(
        [
            _session_start("3-1-dev-1", str(transcript)),
            None,
            None,
            _session_start("3-1-dev-1", str(other)),
        ],
        on_call=script,
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "stalled"
    assert adapter.watcher.calls == 5


def test_children_coming_into_view_rebaseline_the_subagent_key(tmp_path, monkeypatch):
    """A profile declaring both a tree and a spawn marker, named first by an
    id-less Stop (the parent's folder cannot be judged: the tree alone is
    watched) and then by the parent's id: the static children now in view
    change what the key covers, which is a baseline, not movement, so the
    stretch still opens from the naming.

    ABLATION: drop the `sub_children_judged` rebaseline and the newly watched
    children read as movement on tick 2, moving `since_ts`."""
    adapter, _, _ = _agy_idle_run(
        tmp_path, monkeypatch, session_ids=(None, "agy-parent"), on_call=lambda n: None
    )
    adapter.profile = dataclasses.replace(
        adapter.profile, subagent_transcript_dir="{stem}/subagents"
    )
    parent_t = tmp_path / "brain/agy-parent/.system_generated/logs/transcript_full.jsonl"
    _subagent_file(parent_t, "agent-a.jsonl")
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle"]
    assert entries[0]["since_ts"] == 5000.0


def test_spawn_marker_listing_fault_is_crumbed_and_degrades_to_the_parent(tmp_path, monkeypatch):
    """A marker listing that raises is never "no children": it joins the
    `subagent-scan-failed` streak (`path` = the parent's conversation folder),
    and the tick degrades to the parent alone, so the silent parent still opens
    its stretch on time although the child writes.

    ABLATION: swallow the fault into `[]` and the crumb is never written."""
    calls: list[Path] = []

    def denied(template, conversation):
        calls.append(conversation)
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(generic, "_spawned_children", denied)
    adapter, _, brain = _agy_idle_run(tmp_path, monkeypatch)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    assert len(calls) > 3
    entries = adapter.journal.entries
    assert [e["kind"] for e in entries] == ["session-idle"]
    assert entries[0]["since_ts"] == 5000.0
    (failed,) = _lifecycle_events(adapter, "subagent-scan-failed")
    assert failed["path"] == str(brain / "agy-parent")
    assert failed["error"] == "PermissionError: [Errno 13] Permission denied"
    assert _lifecycle_events(adapter, "subagent-scan-recovered") == []


# `_spawned_children` directly: the marker listing's match/skip/raise rules.


def test_spawned_children_lists_each_marked_sibling(tmp_path):
    """A listed child's folder is named whether or not it exists yet; the
    parent's own id, names the template does not match, and an empty listing
    directory's absence are not children."""
    _agy_brain(tmp_path)
    brain = tmp_path / "brain"
    parent = brain / "agy-parent"
    subagents = parent / ".system_generated" / "subagents"
    (subagents / "agy-late.json").write_text("{}")  # spawned, folder not yet written
    (subagents / "agy-parent.json").write_text("{}")  # its own id never counts
    (subagents / "notes.txt").write_text("x")
    assert generic._spawned_children(_AGY_MARKER, parent) == [
        brain / "agy-child",
        brain / "agy-late",
    ]
    assert generic._spawned_children(_AGY_MARKER, brain / "agy-child") == []


def test_spawned_children_matches_the_id_in_a_middle_component(tmp_path):
    """The id may sit in a directory component: a candidate counts only when
    the whole filled-in marker stats, and literal braces stay literal."""
    template = "kids/{session_id}/{{spawned}}.json"
    conversation = tmp_path / "store" / "p"
    (conversation / "kids" / "c1").mkdir(parents=True)
    (conversation / "kids" / "c1" / "{spawned}.json").write_text("{}")
    (conversation / "kids" / "c2").mkdir()  # no marker inside: not a child
    assert generic._spawned_children(template, conversation) == [tmp_path / "store" / "c1"]


def test_spawned_children_propagates_a_listing_or_stat_fault(tmp_path, monkeypatch):
    """Only an absent listing directory or marker reads as absent; every other
    fault propagates for the caller to crumb."""
    _agy_brain(tmp_path)
    parent = tmp_path / "brain" / "agy-parent"

    def denied(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(generic.os, "scandir", denied)
    with pytest.raises(PermissionError):
        generic._spawned_children(_AGY_MARKER, parent)
    monkeypatch.undo()
    monkeypatch.setattr(generic.os, "stat", denied)
    with pytest.raises(PermissionError):
        generic._spawned_children(_AGY_MARKER, parent)


# `_subagent_tree_key` directly: the stat-only walk's skip/raise rules.


def test_subagent_tree_key_of_a_missing_or_file_root_is_empty(tmp_path):
    assert generic._subagent_tree_key(tmp_path / "absent" / "subagents") == (0, 0, 0)
    not_a_dir = tmp_path / "file"
    not_a_dir.write_bytes(b"x")
    assert generic._subagent_tree_key(not_a_dir) == (0, 0, 0)


def test_subagent_tree_key_counts_only_jsonl_transcripts(tmp_path):
    """Recursive, and `*.meta.json` siblings (and any non-jsonl) are not
    transcripts."""
    root = tmp_path / "subagents"
    (root / "workflows" / "wf_1").mkdir(parents=True)
    (root / "agent-a.jsonl").write_bytes(b"12345")
    (root / "agent-a.meta.json").write_bytes(b'{"agentType":"x"}')
    (root / "workflows" / "wf_1" / "agent-b.jsonl").write_bytes(b"123")
    (root / "workflows" / "wf_1" / "notes.txt").write_bytes(b"ignored")
    count, total, newest = generic._subagent_tree_key(root)
    assert (count, total) == (2, 8)
    assert newest == max(
        (root / "agent-a.jsonl").stat().st_mtime_ns,
        (root / "workflows" / "wf_1" / "agent-b.jsonl").stat().st_mtime_ns,
    )


def test_subagent_tree_key_skips_a_file_that_vanishes_mid_walk(tmp_path, monkeypatch):
    """A file listed by the walk but gone by its stat (a subagent's transcript
    rotated away) is skipped, not raised.

    ABLATION: let FileNotFoundError propagate and this raises."""
    root = tmp_path / "subagents"
    root.mkdir()
    (root / "a.jsonl").write_bytes(b"12345")
    gone = root / "b.jsonl"
    gone.write_bytes(b"123")
    real_stat = os.stat

    def stat(path, *args, **kwargs):  # delegates for every other path
        if os.fspath(path) == str(gone):
            raise FileNotFoundError(2, "No such file or directory", str(gone))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(generic.os, "stat", stat)
    count, total, _ = generic._subagent_tree_key(root)
    assert (count, total) == (1, 5)


def test_subagent_tree_key_raises_a_non_enoent_fault(tmp_path, monkeypatch):
    """Any other OSError is a real fault for the caller to crumb, never folded
    into an empty-looking tree."""
    root = tmp_path / "subagents"
    root.mkdir()
    denied = root / "a.jsonl"
    denied.write_bytes(b"12345")
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if os.fspath(path) == str(denied):
            raise PermissionError(13, "Permission denied", str(denied))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(generic.os, "stat", stat)
    with pytest.raises(PermissionError):
        generic._subagent_tree_key(root)


def test_subagent_tree_key_moves_on_an_append_inside_one_mtime_tick(tmp_path):
    """An append to a NON-newest file whose mtime does not advance (a coarse
    clock tick) still moves the key: it is an aggregate, not the newest file's
    (mtime, size)."""
    root = tmp_path / "subagents"
    root.mkdir()
    older, newer = root / "a.jsonl", root / "b.jsonl"
    older.write_bytes(b"1")
    newer.write_bytes(b"2")
    base_ns = 1_700_000_000_000_000_000
    os.utime(older, ns=(base_ns, base_ns))
    os.utime(newer, ns=(base_ns + 1_000, base_ns + 1_000))
    before = generic._subagent_tree_key(root)
    _grow(older, b"more")
    os.utime(older, ns=(base_ns, base_ns))
    after = generic._subagent_tree_key(root)
    assert before[2] == after[2] == base_ns + 1_000
    assert after != before


def test_subagent_tree_key_does_not_follow_a_symlinked_dir(tmp_path):
    """A symlink is neither descended nor counted: the tree is the CLI's own
    files, never a link out of it."""
    root = tmp_path / "subagents"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.jsonl").write_bytes(b"12345")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert generic._subagent_tree_key(root) == (0, 0, 0)


# `session-idle`'s `in_tool` label: the unanswered tool call a claude-jsonl
# stretch is waiting on, read once as the stretch opens.


def _tool_use(call_id: str, name: str, ts: str) -> bytes:
    """A claude assistant line opening tool call `call_id`."""
    entry = {
        "type": "assistant",
        "timestamp": ts,
        "message": {"content": [{"type": "tool_use", "id": call_id, "name": name}]},
    }
    return json.dumps(entry).encode() + b"\n"


def _tool_result(call_id: str) -> bytes:
    """A claude user line answering tool call `call_id`."""
    entry = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": call_id}]},
    }
    return json.dumps(entry).encode() + b"\n"


def _run_silent_stretch(tmp_path, adapter, log, transcript, clock, *, end_call=7):
    """Drive one silent stretch: the pane keeps repainting, the transcript (and any
    tree) holds still past the 60 s grace, then the deadline ends the loop."""

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == end_call:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    return adapter.wait_for_completion(_dev_handle(), spec)


def test_idle_notice_names_the_open_tool_call(tmp_path, monkeypatch):
    """A parent whose last line opens a `Bash` call and then goes silent: the
    stretch's `session-idle` names it.

    ABLATION: drop the `in_tool` kwarg from the append and the key is missing."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["kind"] == "session-idle"
    assert idle["in_tool"] == "Bash"


def test_idle_notice_reports_none_when_no_tool_is_open(tmp_path, monkeypatch):
    """Every call answered — the turn is over — reads "none", explicitly, not
    an absent field (absent means a CLI that cannot tell).

    ABLATION: return None for an empty open set and the field disappears."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z") + _tool_result("t1"))
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["in_tool"] == "none"


def test_idle_notice_names_the_innermost_wait(tmp_path, monkeypatch):
    """The parent waits on an `Agent` call (older), whose subagent waits on a
    `Bash` call (newer); both sit silent. The label names the innermost wait —
    the newest open call across the parent AND its subagent tree.

    ABLATION: read the parent only and the label is `Agent`."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("p1", "Agent", "2026-01-01T00:00:01Z"))
    _subagent_file(
        transcript,
        "workflows/wf_x/agent-a.jsonl",
        _tool_use("s1", "Read", "2026-01-01T00:00:02Z")
        + _tool_result("s1")
        + _tool_use("s2", "Bash", "2026-01-01T00:00:03Z"),
    )
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["in_tool"] == "Bash"


@pytest.mark.parametrize(
    ("name", "slug"),
    [("mcp__srv__x", "mcp"), ("WeirdTool", "other"), ("Bash", "Bash"), ("", "other")],
)
def test_idle_tool_slugs_are_closed(name, slug):
    """Only a Claude built-in passes through: an MCP tool collapses to "mcp"
    (its server name is operator config, never journaled) and any other name to
    "other"."""
    assert generic._idle_tool_slug(name) == slug


def test_idle_notice_maps_an_mcp_call_to_its_slug(tmp_path, monkeypatch):
    """End to end, an open MCP call journals "mcp" — the server name never
    reaches the journal."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("t1", "mcp__secret-server__query", "2026-01-01T00:00:01Z"))
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["in_tool"] == "mcp"
    assert "secret-server" not in json.dumps(idle)


@pytest.mark.parametrize("profile_name", ["gemini", "codex", "copilot"])
def test_idle_notice_omits_in_tool_for_other_parsers(tmp_path, monkeypatch, profile_name):
    """Only a `claude-jsonl` profile is labelled: the tool_use/tool_result shape is
    claude's, so every other parser omits `in_tool` — even over a transcript that
    happens to hold a claude-shaped open call.

    ABLATION: drop the `usage_parser` gate and the field appears ("Bash")."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(
        tmp_path, monkeypatch, profile_name=profile_name
    )
    assert adapter.profile.usage_parser != "claude-jsonl"
    _grow(transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["kind"] == "session-idle"
    assert "in_tool" not in idle


def test_tool_scan_fault_reports_unknown_and_crumbs_once(tmp_path, monkeypatch):
    """A raising read labels its stretch "unknown" — never "none", never an
    absent field — and the streak is crumbed at its transitions only: one
    `tool-scan-failed` (`error`) across two faulted stretches, then one
    `tool-scan-recovered` (`failures`) and a real slug on the third.

    ABLATION: fold the fault into "none" and the first two labels read "none"."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    real = generic.GenericAdapter._open_tool_call
    faults = {"left": 2}

    def open_tool_call(paths):
        if faults["left"]:
            faults["left"] -= 1
            raise PermissionError(13, "Permission denied")
        return real(paths)

    # the staticmethod, never `generic.os` (the global module)
    monkeypatch.setattr(generic.GenericAdapter, "_open_tool_call", staticmethod(open_tool_call))

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S  # stretch crossings at 3, 7, 11
            _grow(log, "\r⠋".encode())
        if call_n == 5:
            _grow(transcript, b'{"type":"assistant"}\n')  # closes stretch 1
        if call_n == 9:
            _grow(transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))  # closes 2
        if call_n == 12:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)

    idles = [e for e in adapter.journal.entries if e["kind"] == "session-idle"]
    assert [e["in_tool"] for e in idles] == ["unknown", "unknown", "Bash"]
    (failed,) = _lifecycle_events(adapter, "tool-scan-failed")
    assert failed["error"] == "PermissionError: [Errno 13] Permission denied"
    (recovered,) = _lifecycle_events(adapter, "tool-scan-recovered")
    assert recovered["failures"] == 2


def test_tool_scan_counts_a_subagent_walk_fault(tmp_path, monkeypatch):
    """A fault listing the subagent tree is a scan fault too: "unknown", crumbed —
    never a parent-only label that could name the wrong (outer) wait.

    ABLATION: catch the walk's fault inside the path listing and the label reads
    the parent's "Agent"."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("p1", "Agent", "2026-01-01T00:00:01Z"))

    def tree_files(root):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(generic, "_subagent_tree_files", tree_files)
    _run_silent_stretch(tmp_path, adapter, log, transcript, clock)
    (idle,) = adapter.journal.entries
    assert idle["in_tool"] == "unknown"
    (failed,) = _lifecycle_events(adapter, "tool-scan-failed")
    assert failed["error"] == "PermissionError: [Errno 13] Permission denied"


def test_session_active_is_unchanged_by_the_label(tmp_path, monkeypatch):
    """The label rides `session-idle` alone: the `session-active` closing a
    labelled stretch carries exactly the fields it always did."""
    adapter, _, log, transcript, clock, _ = _idle_adapter(tmp_path, monkeypatch)
    _grow(transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
            _grow(log, "\r⠋".encode())
        if call_n == 5:
            _grow(transcript, _tool_result("t1"))  # the call returns: stretch closes
        if call_n == 6:
            clock["t"] += 10_000.0

    adapter.watcher = _ScriptedWatcher(
        [_session_start("3-1-dev-1", str(transcript))], on_call=script
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    adapter.wait_for_completion(_dev_handle(), spec)
    # the deadline's jump lets the exit-time sample open a later stretch; the
    # labelled stretch and its close come first
    idle, active = adapter.journal.entries[:2]
    assert idle["in_tool"] == "Bash"
    assert active == {"kind": "session-active", "task_id": "3-1-dev-1", "idle_s": 120.0}


# `_open_tool_call` directly: the tolerant reader's skip rules.


def test_open_tool_call_tolerates_torn_and_garbage_lines(tmp_path):
    """Undecodable bytes, non-JSON, non-dict JSON, odd `message`/`content`
    shapes and a torn final line are skipped; the well-formed lines still
    decide. A missing timestamp sorts oldest.

    ABLATION: let a decode error propagate and this raises."""
    path = tmp_path / "t.jsonl"
    path.write_bytes(
        b"\xff\xfe not utf-8\n"
        b"not json\n"
        b"[1, 2]\n"
        b'{"message": "str"}\n'
        b'{"message": {"content": "str"}}\n'
        b'{"message": {"content": [7, {"type": "tool_use", "name": "Edit"}]}}\n'
        + _tool_use("t1", "Bash", "2026-01-01T00:00:02Z")
        + b'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t0","name":"Grep"}]}}\n'
        + _tool_use("t2", "Read", "2026-01-01T00:00:01Z")
        + b'{"type":"user","message":{"content":[{"type":"tool_res'
    )
    assert generic.GenericAdapter._open_tool_call([path]) == "Bash"
    _grow(path, b"\n" + _tool_result("t1"))
    assert generic.GenericAdapter._open_tool_call([path]) == "Read"
    _grow(path, _tool_result("t2"))
    assert generic.GenericAdapter._open_tool_call([path]) == "Grep"  # no timestamp: oldest
    _grow(path, _tool_result("t0"))
    assert generic.GenericAdapter._open_tool_call([path]) is None
    assert generic.GenericAdapter._open_tool_call([tmp_path / "absent.jsonl"]) is None


def test_open_tool_call_closes_a_forked_copy_from_the_parent(tmp_path):
    """A forked subagent's transcript copies the parent's open `Agent` call
    under the same id; once the parent records its result, the copy is closed
    too, though the child is read after the parent.

    ABLATION: close calls per file in read order and this returns "Agent"."""
    parent = tmp_path / "transcript.jsonl"
    parent.write_bytes(_tool_use("t1", "Agent", "2026-01-01T00:00:01Z") + _tool_result("t1"))
    child = tmp_path / "agent.jsonl"
    child.write_bytes(_tool_use("t1", "Agent", "2026-01-01T00:00:01Z"))
    assert generic.GenericAdapter._open_tool_call([parent, child]) is None
    _grow(child, _tool_use("t2", "Bash", "2026-01-01T00:00:02Z"))
    assert generic.GenericAdapter._open_tool_call([parent, child]) == "Bash"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes unavailable")
def test_open_tool_call_skips_a_fifo(tmp_path, monkeypatch):
    """A FIFO among the paths is never opened — the open would block the wait
    loop — while the regular files still decide.

    ABLATION: remove the regular-file guard and the stubbed open fails."""
    fifo = tmp_path / "agent.jsonl"
    os.mkfifo(fifo)
    regular = tmp_path / "transcript.jsonl"
    regular.write_bytes(_tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    original_open = os.open

    def guarded_open(path, *args, **kwargs):
        if path == fifo:
            raise AssertionError("FIFO would block on open")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded_open)
    assert generic.GenericAdapter._open_tool_call([regular, fifo]) == "Bash"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes unavailable")
def test_open_tool_call_skips_a_fifo_swapped_in_after_the_check(tmp_path, monkeypatch):
    """A FIFO that replaces a transcript between the `is_file` check and the
    open neither blocks the open nor gets read: the open is non-blocking and
    the opened descriptor is re-checked with `fstat`.

    ABLATION: drop O_NONBLOCK and the open-flags assertion fails; drop the
    `fstat` check and the FIFO's buffered "Write" call wins."""
    fifo = tmp_path / "agent.jsonl"
    os.mkfifo(fifo)
    regular = tmp_path / "transcript.jsonl"
    regular.write_bytes(_tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    original_is_file = Path.is_file
    original_open = os.open

    def raced_is_file(path):
        return True if path == fifo else original_is_file(path)

    def nonblocking_open(path, flags, *args, **kwargs):
        if path == fifo:
            assert flags & os.O_NONBLOCK, "FIFO would block on open"
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", raced_is_file)
    monkeypatch.setattr(os, "open", nonblocking_open)
    reader = original_open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    writer = original_open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(writer, _tool_use("t2", "Write", "2026-01-01T00:00:02Z"))
        assert generic.GenericAdapter._open_tool_call([regular, fifo]) == "Bash"
    finally:
        os.close(writer)
        os.close(reader)


def test_open_tool_call_propagates_a_read_fault(tmp_path, monkeypatch):
    """A read fault is the caller's to crumb as "unknown": it propagates, never
    folds into None ("nothing open").

    ABLATION: catch OSError in the reader and this returns None."""
    path = tmp_path / "t.jsonl"
    path.write_bytes(_tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    original_open = os.open

    def failing_open(p, *args, **kwargs):
        if p == path:
            raise PermissionError(13, "Permission denied")
        return original_open(p, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing_open)
    with pytest.raises(PermissionError):
        generic.GenericAdapter._open_tool_call([path])


# ------------------------------------ parked-session signals (DW-348/DW-350)
#
# A CLI parked on a permission / idle / quota prompt looks exactly like a stalled
# one, and the stall wake nudge's trailing Enter can ANSWER the prompt (#727). The
# wait loop latches parked hook events and, at the stall-grace expiry — the one
# decision point — withholds the nudge (hook latch first, then one look at the
# visible pane) and ends the session `stalled` + `parked`. These drive the real
# loop over a scripted watcher, a `_UnitMux` whose screen is stubbed, and a frozen
# clock; the nudge is recorded at the MUX so "no nudge" means none left the
# adapter.

# The #727 captured lines (Claude Code 2.1.246, run 20260826-114252-3da1), built
# by concatenation so this file carries no line the shipped patterns match.
BYPASS_HEADING = "WARNING: Claude Code running in Bypass Permissions " + "mode"
BYPASS_FOOTER = "Enter to confirm · Esc " + "to cancel"


def _hook_event(
    kind,
    notification_type=None,
    *,
    task_id="3-1-dev-1",
    session_id="sess",
    transcript_path=None,
    source=None,
    lineage=None,
    model=None,
):
    return HookEvent(
        ts=1,
        event=kind,
        task_id=task_id,
        session_id=session_id,
        transcript_path=transcript_path,
        path=Path("x"),
        notification_type=notification_type,
        source=source,
        lineage=lineage,
        model=model,
    )


def _parked_adapter(tmp_path, monkeypatch, events, *, screen="", nudges=2, alive=None):
    """A claude dev adapter over a `_UnitMux` (screen stubbed), a 10 s grace with
    `nudges` wake nudges, and a frozen clock the scripted watcher pushes past the
    grace on every idle tick (a None from the script, or the script exhausted)."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux(screen=screen)
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = nudges
    adapter._window_alive = alive or (lambda handle: True)
    clock = _frozen_stall_clock(monkeypatch)
    script = list(events)

    class _Watcher:
        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            event = script.pop(0) if script else None
            if event is None:
                clock["t"] += 11.0  # an idle tick: past the grace
            return event

    adapter.watcher = _Watcher()
    return adapter, mux


def _stall_nudges(mux):
    return [text for _, text in mux.sent if text == generic.STALL_NUDGE_TEXT]


@pytest.mark.parametrize(
    ("subtype", "kind"),
    [
        ("permission_prompt", "PermissionPrompt"),
        ("idle_prompt", "IdlePrompt"),
        ("quota_auto_resume_stale", "QuotaPrompt"),
        ("quota_auto_resume_disabled", "QuotaPrompt"),
        # an MCP server's form / open-this-URL dialog blocks like a permission
        # prompt (DW-434)
        ("elicitation_dialog", "PermissionPrompt"),
        ("elicitation_url_dialog", "PermissionPrompt"),
    ],
)
def test_parked_notification_withholds_the_stall_nudge(tmp_path, monkeypatch, subtype, kind):
    """A claude `Notification` whose subtype the profile maps to a parked kind is
    latched; when the stall grace expires the wake nudge is WITHHELD and the
    session ends `stalled` + `parked`, naming the signal.

    Ablation: drop `parked_now = parked_evidence` (seed it with None) in the stall
    branch and this fails on the two STALL_NUDGE_TEXTs the mux then records."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_hook_event("Notification", subtype)])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert result.parked is True
    assert result.parked_evidence == f"Notification({subtype}) -> {kind}"
    assert _stall_nudges(mux) == []
    # The hook latch decides parked alone: the parked patterns are never
    # consulted, and the stall gate's one capture is the usage-limit look
    # (#610), which a screen without a limit line leaves unset. A
    # PermissionPrompt latch also reads the pane for the auto-deny countdown
    # (#855): once at the latch, once more on the next tick when none is shown.
    notice_reads = ["@1", "@1"] if kind == "PermissionPrompt" else []
    assert mux.captures == [*notice_reads, "@1"]
    assert result.usage_limited is None
    # ...and the engine's dev decider pauses it with budget left (DW-348 AC).
    from bmad_loop.escalation import Action, decide_dev
    from bmad_loop.model import StoryTask

    decision = decide_dev(
        StoryTask(story_key="3-1", epic=3, attempt=1), result, None, Policy(limits=LimitsPolicy())
    )
    assert decision.action == Action.PAUSE
    assert decision.reason.startswith("parked: dev session stalled")


def test_idle_prompt_after_a_resultless_stop_parks_instead_of_nudging(tmp_path, monkeypatch):
    """The real claude order: a turn ends without a result (Stop clears any latch
    and arms the grace), `idle_prompt` follows ~60 s later and re-latches, and the
    grace then expires in silence. The wake nudge is withheld and the session ends
    parked — the intended DW-348 consequence of mapping `idle_prompt`.

    Ablation: delete `idle_prompt` from claude's `[hooks.notification_types]` and
    this fails on the two STALL_NUDGE_TEXTs the mux then records."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Stop"), _hook_event("Notification", "idle_prompt")],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == "Notification(idle_prompt) -> IdlePrompt"
    assert _stall_nudges(mux) == []


def test_the_wait_loop_asks_the_watcher_for_parked_kinds(tmp_path, monkeypatch):
    """The production kind filter handed to `watcher.wait_for` must admit the
    `Notification` carrier and every parked kind — the scripted watchers above
    ignore `kinds`, so without this the latch could be unreachable in production
    while every test stays green.

    Ablation: drop "Notification" from `generic.EVENT_KINDS` and this fails."""
    adapter, _ = _parked_adapter(tmp_path, monkeypatch, [], nudges=0)
    seen: list[set] = []
    inner = adapter.watcher  # advances the frozen clock past the grace

    class _Recording:
        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            seen.append(set(kinds))
            return inner.wait_for(task_id, kinds, timeout_s, since_ns)

    adapter.watcher = _Recording()
    adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert seen
    assert {"Notification", *PARKED_EVENTS} <= seen[0]


@pytest.mark.parametrize(
    "subtype", ["auth_success", "quota_auto_resume_fired", "agent_needs_input", None]
)
def test_unmapped_notification_is_ignored(tmp_path, monkeypatch, subtype):
    """A subtype the profile does not map — or none at all (an older relay) — is
    not a wait on a human: the grace expiry nudges exactly as today.
    `agent_needs_input` also fires for a different (background) session, and the
    payload does not say which trigger fired, so claude leaves it unmapped (DW-434)."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_hook_event("Notification", subtype)])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert result.parked is False
    assert result.parked_evidence is None
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2


def test_a_stop_clears_the_parked_latch(tmp_path, monkeypatch):
    """A completed turn proves the prompt was answered: a (result-less) Stop after
    the parked event drops the latch, and the grace expiry nudges as today.

    Ablation: delete `parked_evidence = None` from the Stop branch and this fails
    on a parked result with no nudges sent."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt"), _hook_event("Stop")],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert result.parked is False
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2


def test_a_direct_parked_kind_latches_like_the_notification_route(tmp_path, monkeypatch):
    """A profile whose CLI has a dedicated native event maps it straight to a
    canonical parked kind; the adapter latches that just the same."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_hook_event("PermissionPrompt")])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked, result.parked_evidence) == (
        "stalled",
        True,
        "PermissionPrompt",
    )
    assert _stall_nudges(mux) == []


def test_parked_latch_marks_the_final_stall_when_nudges_are_spent(tmp_path, monkeypatch):
    """No wake nudges left: the grace expiry was going to stall anyway, and the
    latch still labels that stall parked so the engine pauses instead of retrying."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_hook_event("Notification", "idle_prompt")], nudges=0
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert mux.sent == []


def test_parked_latch_after_the_nudges_ran_out_marks_the_stall(tmp_path, monkeypatch):
    """The latch arriving after the one wake nudge was spent still labels the
    final stall — and the nudge that went out BEFORE it is not retracted."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [None, _hook_event("Notification", "permission_prompt")],
        nudges=1,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT]


def test_a_dead_window_is_crashed_not_parked(tmp_path, monkeypatch):
    """Window death outranks the latch: the re-probe before the stall finds the
    window gone, and a CLI that is gone is not waiting on anyone."""
    answers = iter([True, False])
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt")],
        alive=lambda handle: next(answers),
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "crashed"
    assert result.parked is False
    assert result.parked_evidence is None


@pytest.mark.parametrize("line", [BYPASS_HEADING, BYPASS_FOOTER])
def test_pane_matched_prompt_withholds_the_stall_nudge(tmp_path, monkeypatch, line):
    """No hook signal, but the visible pane shows a prompt a shipped claude
    `parked_prompt_patterns` entry matches (#727's captured dialog): the nudge due
    at grace expiry is withheld and the evidence quotes pattern and line. The
    screen carries ANSI styling and CR line ends, as a real capture can.

    Ablation: delete `parked_now = parked_hit[0]` (the parked-set arm of the
    shared `_pane_evidence` look in the stall-expiry gate) and this fails on the
    STALL_NUDGE_TEXT the mux then records."""
    screen = f"\x1b[1m  {line}\x1b[0m\r\n\r\n❯ 1. No, exit\r\n  2. Yes, I accept\r\n"
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=screen)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence is not None
    assert result.parked_evidence.startswith("pane matched ")
    assert result.parked_evidence.endswith(line)
    assert mux.sent == []
    assert mux.captures == ["@1"]


@pytest.mark.parametrize(
    "rows",
    [
        # dracic's measured footer rows (#727): width 30 autowraps mid-word,
        # width 24 word-wraps at a space capture-pane then trimmed
        [" Enter to confirm · Esc to can", "cel"],
        [" Enter to confirm · Esc", "to cancel"],
    ],
    ids=["width-30", "width-24"],
)
def test_wrapped_pane_prompt_withholds_the_stall_nudge(tmp_path, monkeypatch, rows):
    """The dialog footer wrapped across two rows of a narrow pane (#727): no
    single row matches, but the joined rows do, so the nudge due at grace expiry
    is still withheld and the evidence quotes the joined line.

    Ablation: skip the window pass in `panematch.match_rows` (return None after
    the row pass) and this fails on the STALL_NUDGE_TEXT the mux then records."""
    body = "\r\n".join(rows)
    screen = f" Do you trust the files in this folder?\r\n\r\n\x1b[2m{body}\x1b[0m\r\n"
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=screen)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence is not None
    assert result.parked_evidence.startswith("pane matched ")
    assert result.parked_evidence.endswith(BYPASS_FOOTER)
    assert mux.sent == []
    assert mux.captures == ["@1"]


# DW-339's operator capture: raw `tmux pipe-pane` bytes of a claude trust prompt
# left parked for 80 s (Claude Code 2.1.284; provenance in the sibling .md).
TRUST_PROMPT_LOG = Path(__file__).parent / "fixtures" / "claude-trust-prompt-parked.pipe-pane.log"
_CHA = regex.compile(rb"\x1b\[(\d*)G")
_NON_CHA_ESCAPE = regex.compile(
    rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|P.*?\x1b\\|[0-~])", regex.S
)


def _render_pane(raw: bytes) -> str:
    """The visible text `capture-pane -p` shows for the DW-339 capture: each CHA
    (`ESC[<n>G`) pads the line out to its column, and every other escape is
    dropped. The capture separates words with CHA, so a raw-byte match cannot
    find the footer. Its only other cursor moves (`ESC[1C`, `ESC[4A`) come after
    the footer and are followed by nothing but terminal queries, so dropping
    them loses no text. A capture that moves the cursor and then prints needs a
    real terminal model. CRs are dropped, so a Windows `autocrlf` checkout
    renders the same."""
    rows = []
    for line in raw.replace(b"\r", b"").split(b"\n"):
        row = ""
        pos = 0
        for m in _CHA.finditer(line):
            row += _NON_CHA_ESCAPE.sub(b"", line[pos : m.start()]).decode()
            row = row.ljust(int(m.group(1) or b"1") - 1)
            pos = m.end()
        row += _NON_CHA_ESCAPE.sub(b"", line[pos:]).decode()
        rows.append(row.rstrip())
    return "\n".join(rows)


def test_parked_trust_prompt_capture_is_parked_and_no_work(tmp_path, monkeypatch):
    """DW-339, replayed from the committed capture: the trust prompt paints once
    within 5 s and the log stays byte-static for the 80 s the operator watched.
    The operator's 5 s size samples (see the sibling .md) show no timer repaint,
    and the trailing terminal queries were never re-sent. So no tick after
    FIRST_FRAME_S sees the pane change, and `activity_seen` stays False. At grace expiry the shipped claude footer pattern (the #727 footer,
    identical on this dialog) matches the rendered screen: the due nudge is
    withheld and the session ends `stalled` + `parked` with `produced_work` False,
    so it pauses instead of retrying.

    ABLATION: drop the `> FIRST_FRAME_S` guard in `sample_frame` and the one paint
    counts as work (True)."""
    raw = TRUST_PROMPT_LOG.read_bytes()
    screen = _render_pane(raw)
    assert "Quick safety check: Is this a project you created or one you trust?" in screen
    assert BYPASS_FOOTER in [row.strip() for row in screen.splitlines()]  # rendered only
    assert BYPASS_FOOTER.encode() not in raw
    assert BYPASS_HEADING not in screen  # the footer alone labels this dialog

    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    mux = _UnitMux(screen=screen)
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 70.0  # the static stretch outlasts the 60 s bar
    adapter._stall_nudges = 1  # a nudge is due at expiry: the gate must withhold it
    adapter._window_alive = lambda handle: True
    log = _pane_log(adapter, "3-1-dev-1", 0)  # 0 B at launch, as captured
    clock = _steerable_clock(monkeypatch)
    launched = clock["t"]

    def script(call_n):
        if call_n == 1:
            clock["t"] += 1.0  # the whole capture lands inside the startup window
            _grow(log, raw)
        else:
            clock["t"] += 5.0  # the operator's 5 s samples: no byte ever added

    adapter.watcher = _ScriptedWatcher([], on_call=script)
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=1000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)

    assert clock["t"] - launched > 60.0  # parked past the capture's bar before expiry
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence is not None
    assert result.parked_evidence.endswith(BYPASS_FOOTER)
    assert mux.sent == []
    assert result.stop_seen is False
    assert result.produced_work is False


def test_clean_pane_nudges_exactly_as_today(tmp_path, monkeypatch):
    """A screen with nothing parked-shaped on it changes nothing: both wake nudges
    go out (one capture before each), then the ordinary stall — whose own expiry
    reads the screen once more (DW-433)."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [], screen="Running the test suite…\n❯ \n"
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", False)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    assert mux.captures == ["@1", "@1", "@1"]
    assert _lifecycle_events(adapter, "parked-probe-failed") == []  # a clean look (DW-448)


def test_pane_matched_prompt_marks_the_stall_when_no_nudges_are_configured(tmp_path, monkeypatch):
    """`dev_stall_nudges = 0`: no nudge is ever due, yet the grace expiry still
    reads the screen, so a parked dialog labels the stall parked and the engine
    pauses instead of retrying (DW-433).

    Ablation: restore `and nudge_due` on the pane read in the stall-expiry gate
    and this fails on an unparked stall with no capture made."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=BYPASS_FOOTER, nudges=0)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence is not None
    assert result.parked_evidence.endswith(BYPASS_FOOTER)
    assert mux.sent == []
    assert mux.captures == ["@1"]


def test_pane_prompt_after_the_last_nudge_marks_the_final_stall(tmp_path, monkeypatch):
    """The screen was clean when the one wake nudge went out; a dialog painted
    after it is caught at the final expiry, with no nudge left to withhold
    (DW-433). The nudge already sent is not retracted.

    Ablation: restore `and nudge_due` on the pane read and this fails on an
    unparked stall."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], nudges=1)
    send = mux.send_text

    def send_then_paint(window_id, text):
        send(window_id, text)
        mux.screen = f"  {BYPASS_HEADING}\n  {BYPASS_FOOTER}\n"

    mux.send_text = send_then_paint
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence is not None
    assert result.parked_evidence.endswith(BYPASS_HEADING)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT]
    assert mux.captures == ["@1", "@1"]


def test_failed_pane_capture_degrades_to_the_nudge(tmp_path, monkeypatch):
    """Observation that degrades: a capture the backend cannot make reads as a
    clean screen, never as a crash or a parked verdict."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=BYPASS_FOOTER)

    def fail(window_id):
        raise MultiplexerError("capture-pane: can't find window")

    mux.capture_pane = fail
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", False)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    # ...but not silently (DW-448): one crumb per failed look, i.e. per expiry
    # (two nudging ones plus the final stall). Ablation: drop the capture-arm
    # `_note_lifecycle` and this fails on an empty list.
    crumbs = _lifecycle_events(adapter, "parked-probe-failed")
    assert [(c["reason"], c["error"]) for c in crumbs] == [
        ("capture-failed", "MultiplexerError: capture-pane: can't find window")
    ] * 3


def test_backend_without_capture_pane_degrades_to_the_nudge(tmp_path, monkeypatch):
    """A duck-typed out-of-tree backend predating the method is read as a clean
    screen too."""
    adapter, _ = _parked_adapter(tmp_path, monkeypatch, [])

    class _OldMux:
        def __init__(self):
            self.sent = []

        def has_session(self, name):
            return True

        def send_text(self, window_id, text):
            self.sent.append((window_id, text))

    old = _OldMux()
    adapter.mux = old
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", False)
    assert _stall_nudges(old) == [generic.STALL_NUDGE_TEXT] * 2
    # configuration, not a fault: no `parked-probe-failed` crumb (DW-448)
    assert _lifecycle_events(adapter, "parked-probe-failed") == []


def test_the_seam_default_capture_pane_raises_the_seam_error():
    """`TerminalMultiplexer.capture_pane` is non-abstract so released backends keep
    loading; its default is the "cannot capture" the stall gate degrades on."""
    from bmad_loop.adapters.multiplexer import TerminalMultiplexer

    with pytest.raises(MultiplexerError, match="cannot capture"):
        TerminalMultiplexer.capture_pane(object(), "@1")  # type: ignore[arg-type]


def test_runaway_parked_pattern_degrades_to_the_nudge(tmp_path, monkeypatch):
    """A pattern that blows the per-search timeout declines the match (the
    env-fault doctrine), so the nudge goes out."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=BYPASS_FOOTER, nudges=1)

    class _Runaway:
        pattern = "runaway"

        def search(self, line, timeout=None):
            assert timeout == generic.PARKED_PROMPT_MATCH_TIMEOUT_S
            raise TimeoutError

    adapter._parked_prompt_patterns = (_Runaway(),)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", False)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT]
    # ...but not silently (DW-448): one crumb per expiry, naming the pattern.
    # Ablation: drop the timeout-arm `_note_lifecycle` and this fails.
    crumbs = _lifecycle_events(adapter, "parked-probe-failed")
    assert [(c["reason"], c["pattern"], c["error"]) for c in crumbs] == [
        ("match-timeout", "runaway", "TimeoutError: ")
    ] * 2


def test_profile_without_parked_patterns_never_captures(tmp_path, monkeypatch):
    """Inert for a profile that declares no patterns: the screen is not read."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=BYPASS_FOOTER, nudges=1)
    adapter._parked_prompt_patterns = ()
    adapter._usage_limit_patterns = ()
    adapter._usage_wait_patterns = ()
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", False)
    assert mux.captures == []
    assert _lifecycle_events(adapter, "parked-probe-failed") == []  # config, not a fault


# ------------------------------------------ usage-limit pane gates (#610)
#
# Claude Code stopped behind a usage limit idles exactly like a parked prompt;
# the stall-expiry gate's one capture is matched against the usage-limit lists
# too, and the timeout-fired path takes one look of its own. A live match is
# recorded as `usage_limited` (which `_classify_env_fault` and both pause reasons
# read); a dead window never is.


@pytest.mark.parametrize(
    ("line", "field", "usage_class"),
    [
        (USAGE_CREDITS_LINE, "usage_limit_patterns", USAGE_LIMIT_BLOCKED),
        (USAGE_SESSION_LINE, "usage_wait_patterns", USAGE_LIMIT_WAIT),
    ],
)
@pytest.mark.parametrize("nudges", [0, 2])
def test_stall_expiry_on_usage_limit_line_is_parked_and_usage_limited(
    tmp_path, monkeypatch, line, field, usage_class, nudges
):
    """No hook latch, a usage-limit line on the visible pane: the stall-grace
    expiry ends the session `stalled` + `parked`, with `usage_limited` naming
    the matched pattern and quoting the line — whether a nudge was due (2) or
    none is configured (0). Either list counts, and `usage_limit_class` names
    which one (DW-591); one capture serves the parked and both usage sets.

    Ablation: drop the usage sets from the stall gate's `_pane_evidence` call
    (usage_now stays None) and this fails on an unparked stall with
    `usage_limited` None."""
    screen = f"\x1b[2m{line}\x1b[0m\r\n\r\n❯ \r\n"
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], screen=screen, nudges=nudges)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited is not None
    pattern = getattr(adapter.profile, field)[0]
    assert result.usage_limited == f"pane matched {pattern!r}: {line.strip()}"
    assert result.usage_limit_class == usage_class
    assert result.parked_evidence == result.usage_limited  # no latch: the limit IS the park
    assert mux.sent == []
    assert mux.captures == ["@1"]


def test_blocked_line_outranks_a_wait_line_on_one_screen(tmp_path, monkeypatch):
    """The two lists are disjoint by contract, but a screen showing both a
    session-window wait line and, BELOW it, a credit-exhaustion line is
    `blocked` (DW-591): an operator must act. The wait line comes first in row
    order, so a merged search would have picked it. Same at the stall-expiry
    gate and the timeout-fired look, each still one capture.

    Ablation: swap `_usage_hit`'s order (wait checked first) and this fails
    on `wait`."""
    both = f"{USAGE_SESSION_LINE}\n{USAGE_CREDITS_LINE}\n❯ \n"
    stall_dir = tmp_path / "stall"
    stall_dir.mkdir()
    adapter, mux = _parked_adapter(stall_dir, monkeypatch, [], screen=both, nudges=0)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(stall_dir))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED
    assert result.usage_limited == _usage_evidence(adapter)
    assert result.usage_limit_resets is None  # the credits line names no reset
    assert mux.captures == ["@1"]

    timeout_dir = tmp_path / "timeout"
    timeout_dir.mkdir()
    timed, clock = _timeout_clock_adapter(timeout_dir, monkeypatch)
    timed_mux = _UnitMux(screen=both)
    timed.mux = timed_mux

    def advance(call_n):
        clock["mono"] += 11.0

    timed.watcher = _ScriptedWatcher([], on_call=advance)
    late = timed.wait_for_completion(_dev_handle(), _short_spec(timeout_dir))
    assert late.status == "timeout"
    assert late.usage_limit_class == USAGE_LIMIT_BLOCKED
    assert late.usage_limited == _usage_evidence(timed)
    assert timed_mux.captures == ["@1"]


@pytest.mark.parametrize(
    "events",
    [[], [_hook_event("Notification", "idle_prompt")]],
    ids=["no-latch", "idle-latch"],
)
def test_usage_line_withholds_the_stall_nudge(tmp_path, monkeypatch, events):
    """Nudges available and a usage-limit line on screen: the wake nudge is
    WITHHELD (it could only reproduce the limit line) and the
    `stall-nudge-withheld` crumb carries `usage_limited`. With claude's
    `idle_prompt` latch already supplying the parked evidence, the usage look
    still runs and is still recorded.

    Ablation: drop the usage sets from the stall gate's `_pane_evidence` call
    and the no-latch case sends two STALL_NUDGE_TEXTs; the
    latched case loses `usage_limited` from the crumb and the result."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, events, screen=f"{USAGE_CREDITS_LINE}\n", nudges=2
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    evidence = _usage_evidence(adapter)
    assert _stall_nudges(mux) == []
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == evidence
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED
    (withheld,) = _lifecycle_events(adapter, "stall-nudge-withheld")
    assert withheld["usage_limited"] == evidence
    assert withheld["nudge_due"] is True
    if events:
        assert result.parked_evidence == "Notification(idle_prompt) -> IdlePrompt"
        assert withheld["evidence"] == "Notification(idle_prompt) -> IdlePrompt"
    else:
        assert withheld["evidence"] == evidence


def test_timeout_with_usage_line_visible_is_usage_limited(tmp_path, monkeypatch):
    """The session clock ran out while the CLI sat behind the session-window
    limit: the timeout-fired path's one look at the pane records `usage_limited`
    (the status stays `timeout`). A clean screen on the same path leaves it
    unset, so the field is the match's, not the timeout's."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    mux = _UnitMux(screen=f"working…\n{USAGE_SESSION_LINE}\n")
    adapter.mux = mux

    def advance(call_n):
        clock["mono"] += 11.0

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert result.status == "timeout"
    pattern = adapter.profile.usage_wait_patterns[0]
    assert result.usage_limited == f"pane matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert mux.captures == ["@1"]

    mux.screen = "working…\n❯ \n"
    clock["mono"] = 1000.0
    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    clean = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert clean.status == "timeout"
    assert clean.usage_limited is None
    assert clean.usage_limit_class is None


def test_timeout_with_wrapped_usage_line_is_usage_limited(tmp_path, monkeypatch):
    """The session-window limit line wrapped across two rows of a narrow pane:
    the timeout-fired look still records `usage_limited`, quoting the joined
    line, and the reset clause parses from it."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(generic, "_local_now", lambda: QUOTA_NOW)
    head, tail = USAGE_SESSION_LINE[:30], USAGE_SESSION_LINE[30:]
    mux = _UnitMux(screen=f"working…\n{head}\n{tail}\n❯ \n")
    adapter.mux = mux

    def advance(call_n):
        clock["mono"] += 11.0

    adapter.watcher = _ScriptedWatcher([], on_call=advance)
    result = adapter.wait_for_completion(_dev_handle(), _short_spec(tmp_path))
    assert result.status == "timeout"
    pattern = adapter.profile.usage_wait_patterns[0]
    assert result.usage_limited == f"pane matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"
    assert result.usage_limit_resets == QUOTA_RESETS
    assert mux.captures == ["@1"]


def test_dead_window_is_never_usage_limited(tmp_path, monkeypatch):
    """A usage-limit line still captures off a dead (remain-on-exit) pane, but a
    CLI that is gone is not waiting on a limit: the stall re-probe finding the
    window dead is `crashed`, never parked or usage-limited, and a timeout whose
    liveness check finds it dead leaves `usage_limited` unset."""
    stall_dir = tmp_path / "stall"
    stall_dir.mkdir()
    adapter, mux = _parked_adapter(
        stall_dir, monkeypatch, [], screen=f"{USAGE_CREDITS_LINE}\n", nudges=2
    )
    # alive on every tick, dead at the re-probe right after the gate's verdict
    adapter._window_alive = lambda handle: not _lifecycle_events(adapter, "stall-nudge-withheld")
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(stall_dir))
    assert result.status == "crashed"
    assert result.parked is False
    assert result.usage_limited is None
    assert result.usage_limit_class is None
    assert _stall_nudges(mux) == []
    assert mux.captures == ["@1"]  # the line WAS seen: the probe is what declined it

    timeout_dir = tmp_path / "timeout"
    timeout_dir.mkdir()
    timed, clock = _timeout_clock_adapter(timeout_dir, monkeypatch)
    timed_mux = _UnitMux(screen=f"{USAGE_SESSION_LINE}\n")
    timed.mux = timed_mux
    timed._window_alive = lambda handle: not _lifecycle_events(timed, "timeout-fired")

    def advance(call_n):
        clock["mono"] += 11.0

    timed.watcher = _ScriptedWatcher([], on_call=advance)
    late = timed.wait_for_completion(_dev_handle(), _short_spec(timeout_dir))
    assert late.status == "timeout"
    assert late.usage_limited is None
    assert late.usage_limit_class is None
    assert timed_mux.captures == ["@1"]


def test_profile_without_usage_patterns_never_captures_for_them(tmp_path, monkeypatch):
    """Inert without usage patterns: with a hook latch deciding parked (so the
    parked patterns are not consulted either) the stall gate never reads the
    screen, and neither does the timeout-fired path — a limit line on screen
    notwithstanding."""
    stall_dir = tmp_path / "stall"
    stall_dir.mkdir()
    adapter, mux = _parked_adapter(
        stall_dir,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt")],
        screen=f"{USAGE_CREDITS_LINE}\n",
    )
    adapter._usage_limit_patterns = ()
    adapter._usage_wait_patterns = ()
    adapter._auto_deny_patterns = ()  # the #855 countdown read is another look
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(stall_dir))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited is None
    assert mux.captures == []
    assert _lifecycle_events(adapter, "parked-probe-failed") == []  # config, not a fault

    timeout_dir = tmp_path / "timeout"
    timeout_dir.mkdir()
    timed, clock = _timeout_clock_adapter(timeout_dir, monkeypatch)
    timed_mux = _UnitMux(screen=f"{USAGE_SESSION_LINE}\n")
    timed.mux = timed_mux
    timed._usage_limit_patterns = ()
    timed._usage_wait_patterns = ()
    timed._parked_prompt_patterns = ()  # the timeout's parked look (#727) shares it

    def advance(call_n):
        clock["mono"] += 11.0

    timed.watcher = _ScriptedWatcher([], on_call=advance)
    late = timed.wait_for_completion(_dev_handle(), _short_spec(timeout_dir))
    assert (late.status, late.usage_limited) == ("timeout", None)
    assert timed_mux.captures == []


# --- #727 timeout parked check, #855 live parked notice ---------------------

# The countdown Claude Code printed above the #855 report's permission prompt,
# split like the profile comment so this file never quotes the whole line.
AUTO_DENY_LINE = (
    "⚠ Claude Code will automatically deny this reques"
    + "t in 2:00, to avoid blocking progress on an unattended session"
)


def _parked_timeout_adapter(
    tmp_path, monkeypatch, events, *, screen="", timeout_s=30.0, on_call=None
):
    """`_timeout_clock_adapter` with the stall grace off, a `_UnitMux` showing
    `screen`, a fake journal, and `events` scripted one per wait (each call
    pushes the monotonic clock 11 s, then runs `on_call(n)` when given)."""
    adapter, clock = _timeout_clock_adapter(tmp_path, monkeypatch)
    adapter._stall_grace_s = 0.0
    mux = _UnitMux(screen=screen)
    adapter.mux = mux
    adapter.journal = _FakeJournal()

    def advance(call_n):
        clock["mono"] += 11.0
        if on_call is not None:
            on_call(call_n)

    adapter.watcher = _ScriptedWatcher(events, on_call=advance)
    return adapter, mux, clock, _short_spec(tmp_path, timeout_s=timeout_s)


def _journaled(adapter, kind):
    return [e for e in adapter.journal.entries if e["kind"] == kind]


def test_timeout_with_a_latched_permission_prompt_is_parked(tmp_path, monkeypatch):
    """The session clock ran out while the CLI sat on a permission prompt the hook
    latched (#727): the result stays `timeout` but is `parked`, naming the latch,
    so the engine pauses it instead of retrying. A clean screen proves the latch
    decides it, not the pane.

    ABLATION: seed the timeout's `parked_now` with None instead of the latch and
    this fails (`parked` False)."""
    adapter, mux, _, spec = _parked_timeout_adapter(
        tmp_path, monkeypatch, [_hook_event("Notification", "permission_prompt")]
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert result.parked is True
    assert result.parked_evidence == "Notification(permission_prompt) -> PermissionPrompt"
    assert result.usage_limited is None


def test_timeout_with_a_parked_footer_on_screen_is_parked(tmp_path, monkeypatch):
    """No hook latch, but the dialog footer is on the visible pane when the clock
    runs out: the timeout's one look matches the profile's parked patterns."""
    adapter, mux, _, spec = _parked_timeout_adapter(
        tmp_path, monkeypatch, [], screen=f"Bypass Permissions mode\n{BYPASS_FOOTER}\n"
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", True)
    assert result.parked_evidence is not None
    assert BYPASS_FOOTER in result.parked_evidence
    assert mux.captures == ["@1"]  # one capture serves the parked and usage sets


def test_timeout_parked_check_ignores_a_dead_window(tmp_path, monkeypatch):
    """A window that died by the timeout waits on nobody: the latch and the
    footer still on a remain-on-exit pane are no evidence."""
    adapter, _, _, spec = _parked_timeout_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt")],
        screen=f"{BYPASS_FOOTER}\n",
    )
    adapter._window_alive = lambda handle: not _lifecycle_events(adapter, "timeout-fired")
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert result.parked is False
    assert result.parked_evidence is None


def test_timeout_parked_check_needs_an_idle_transcript(tmp_path, monkeypatch):
    """A transcript written inside QUOTA_WAIT_IDLE_S is a CLI that got past its
    prompt and worked on, so the timeout is an ordinary one; the same latch over
    a transcript idle past it parks. Unanswered tool calls are deliberately not
    consulted: a live permission prompt is one.

    ABLATION: drop the idle gate and the first run reads `parked` True."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    latch = _hook_event("Notification", "permission_prompt", transcript_path=str(transcript))

    def answered(call_n):
        if call_n == 2:  # the write after the latch: the prompt was answered
            with transcript.open("ab") as fh:
                fh.write(b'{"type":"assistant"}\n')

    busy_dir = tmp_path / "busy"
    busy_dir.mkdir()
    adapter, _, _, spec = _parked_timeout_adapter(busy_dir, monkeypatch, [latch], on_call=answered)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.status == "timeout"
    assert result.parked is False

    idle_dir = tmp_path / "idle"
    idle_dir.mkdir()
    adapter, _, _, spec = _parked_timeout_adapter(
        idle_dir, monkeypatch, [latch], timeout_s=generic.QUOTA_WAIT_IDLE_S + 60.0
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", True)


def test_timeout_parked_check_samples_the_transcript_fresh(tmp_path, monkeypatch):
    """The prompt sat unanswered past QUOTA_WAIT_IDLE_S, then the transcript moved
    in the last wait, after the final heartbeat sample: the prompt was answered.
    The timeout samples the transcript before its verdict, so the last
    heartbeat's stale idle age does not park a working session.

    ABLATION: drop the timeout's `sample_transcript` call and this reads
    `parked` True."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    latch = _hook_event("Notification", "permission_prompt", transcript_path=str(transcript))
    timeout_s = generic.QUOTA_WAIT_IDLE_S + 60.0

    def answered_late(call_n):
        # the wait that crosses the deadline: no heartbeat runs after it
        if clock["mono"] >= 1000.0 + timeout_s and not answered_late.done:
            answered_late.done = True
            with transcript.open("ab") as fh:
                fh.write(b'{"type":"assistant"}\n')

    answered_late.done = False
    adapter, _, clock, spec = _parked_timeout_adapter(
        tmp_path, monkeypatch, [latch], timeout_s=timeout_s, on_call=answered_late
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert answered_late.done
    assert (result.status, result.parked) == ("timeout", False)


def test_timeout_parked_check_reads_the_latch_baseline(tmp_path, monkeypatch):
    """A prompt reached in the clock's final QUOTA_WAIT_IDLE_S: the write that
    asked for the permission keeps the transcript fresh, but nothing was written
    after the latch, so the prompt is still unanswered and the session parks.
    A pane match carries no latch-time baseline and keeps the idle gate.

    ABLATION: drop `latch_unmoved` from the idle gate and the latch run reads
    `parked` False."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"assistant"}\n')
    latch = _hook_event("Notification", "permission_prompt", transcript_path=str(transcript))

    latch_dir = tmp_path / "latch"
    latch_dir.mkdir()
    adapter, _, _, spec = _parked_timeout_adapter(latch_dir, monkeypatch, [latch])
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", True)
    assert result.parked_evidence == "Notification(permission_prompt) -> PermissionPrompt"

    pane_dir = tmp_path / "pane"
    pane_dir.mkdir()
    named = _hook_event("SessionStart", transcript_path=str(transcript))
    adapter, _, _, spec = _parked_timeout_adapter(
        pane_dir, monkeypatch, [named], screen=f"{BYPASS_FOOTER}\n"
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", False)


def test_timeout_discards_a_latch_the_transcript_moved_past(tmp_path, monkeypatch):
    """The prompt was answered (a write after the latch), then a silent tool ran
    past QUOTA_WAIT_IDLE_S before the clock ran out: the latch is stale, so the
    timeout is an ordinary one. The pane still decides, so a prompt on screen
    by then parks with its own evidence.

    ABLATION: keep the latch when its key has moved and the first run reads
    `parked` True."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    latch = _hook_event("Notification", "permission_prompt", transcript_path=str(transcript))
    timeout_s = generic.QUOTA_WAIT_IDLE_S + 60.0

    def answered(call_n):
        if call_n == 2:
            with transcript.open("ab") as fh:
                fh.write(b'{"type":"assistant"}\n')

    gone_dir = tmp_path / "gone"
    gone_dir.mkdir()
    adapter, mux, _, spec = _parked_timeout_adapter(
        gone_dir, monkeypatch, [latch], timeout_s=timeout_s, on_call=answered
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", False)
    assert result.parked_evidence is None
    assert mux.captures  # the stale latch handed the verdict to the pane

    shown_dir = tmp_path / "shown"
    shown_dir.mkdir()
    adapter, _, _, spec = _parked_timeout_adapter(
        shown_dir,
        monkeypatch,
        [latch],
        screen=f"{BYPASS_FOOTER}\n",
        timeout_s=timeout_s,
        on_call=answered,
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert (result.status, result.parked) == ("timeout", True)
    assert result.parked_evidence is not None
    assert BYPASS_FOOTER in result.parked_evidence


def test_session_parked_carries_the_auto_deny_deadline(tmp_path, monkeypatch):
    """A PermissionPrompt latch journals `session-parked` with the pane, the hook
    subtype and the deadline read off the #855 countdown (wall clock 5000 + 2:00);
    one capture at the latch, no retry once it parsed. The session then times out
    with the notice still open: one `session-unparked`, `how="ended"`."""
    adapter, mux, _, spec = _parked_timeout_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt")],
        screen=f"{AUTO_DENY_LINE}\n\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n",
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    parked = _journaled(adapter, "session-parked")
    assert parked == [
        {
            "kind": "session-parked",
            "task_id": "3-1-dev-1",
            "pane": "@1",
            "subtype": "permission_prompt",
            "auto_deny_at": 5120.0,
        }
    ]
    # latch read, then the timeout's own look; no retry
    assert mux.captures == ["@1", "@1"]
    assert _journaled(adapter, "session-unparked") == [
        {"kind": "session-unparked", "task_id": "3-1-dev-1", "how": "ended"}
    ]
    assert [c["how"] for c in _lifecycle_events(adapter, "session-unparked")] == ["ended"]


def test_session_parked_omits_an_unpainted_deadline_and_retries_once(tmp_path, monkeypatch):
    """No countdown on screen at the latch: `session-parked` goes out without
    `auto_deny_at`, and the next tick parses once more. Painted by then, a second
    `session-parked` carries it; a screen that never paints one gets exactly one
    retry, never a poll."""
    adapter, mux, clock, spec = _parked_timeout_adapter(
        tmp_path, monkeypatch, [_hook_event("Notification", "permission_prompt")]
    )

    def paint(call_n):
        clock["mono"] += 11.0
        if call_n == 2:
            mux.screen = f"{AUTO_DENY_LINE}\n"

    adapter.watcher = _ScriptedWatcher(
        [_hook_event("Notification", "permission_prompt")], on_call=paint
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    parked = _journaled(adapter, "session-parked")
    assert len(parked) == 2
    assert "auto_deny_at" not in parked[0]
    assert parked[1]["auto_deny_at"] == 5120.0
    assert len(_journaled(adapter, "session-unparked")) == 1

    blank_dir = tmp_path / "blank"
    blank_dir.mkdir()
    adapter, mux, _, spec = _parked_timeout_adapter(
        blank_dir, monkeypatch, [_hook_event("Notification", "permission_prompt")]
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    assert [("auto_deny_at" in e) for e in _journaled(adapter, "session-parked")] == [False]
    # latch read, its one retry, then the timeout's look
    assert mux.captures == ["@1", "@1", "@1"]


def test_session_unparked_once_on_stop(tmp_path, monkeypatch):
    """A Stop proves the prompt was answered: one `session-unparked`, `how="stop"`,
    and nothing more at the exit."""
    adapter, _, _, spec = _parked_timeout_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt"), _hook_event("Stop")],
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    assert len(_journaled(adapter, "session-parked")) == 1
    assert [e["how"] for e in _journaled(adapter, "session-unparked")] == ["stop"]


def test_session_unparked_once_on_transcript_activity(tmp_path, monkeypatch):
    """A heartbeat transcript sample that moved off the latch-time baseline closes
    the notice, `how="activity"`, once; the exit adds no `ended`."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    adapter, _, clock, spec = _parked_timeout_adapter(tmp_path, monkeypatch, [], timeout_s=90.0)

    def work(call_n):
        clock["mono"] += 11.0
        if call_n == 2:
            _grow(transcript, b'{"type":"assistant"}\n')

    adapter.watcher = _ScriptedWatcher(
        [_hook_event("Notification", "permission_prompt", transcript_path=str(transcript))],
        on_call=work,
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    assert len(_journaled(adapter, "session-parked")) == 1
    assert [e["how"] for e in _journaled(adapter, "session-unparked")] == ["activity"]


def test_parked_wait_s_sums_closed_and_open_notices(tmp_path, monkeypatch):
    """`parked_wait_s` sums every parked notice of the session: a closed one at
    the LONGER of its monotonic and wall spans (here a 40 s wall step beats the
    monotonic span), plus one still open at the exit counted up to it.

    ABLATION: drop the `parked_wait_s` stamp from `wait_for_completion` and the
    result reads 0.0; drop the accrual from `_note_session_unparked` and the
    closed notice's 40 s is lost."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    adapter, _, clock, spec = _parked_timeout_adapter(tmp_path, monkeypatch, [], timeout_s=200.0)

    def tick(call_n):
        clock["mono"] += 11.0
        if call_n == 2:
            # the prompt was answered: the CLI writes again, and the wall clock
            # stepped further than the monotonic one moved
            _grow(transcript, b'{"type":"assistant"}\n')
            clock["wall"] += 40.0

    unparked_at = []
    unpark = adapter._note_session_unparked

    def spy(handle, notice, how):
        unparked_at.append((how, clock["mono"]))
        unpark(handle, notice, how)

    adapter._note_session_unparked = spy
    latch = _hook_event("Notification", "permission_prompt", transcript_path=str(transcript))
    adapter.watcher = _ScriptedWatcher(
        [latch, None, None, None, None, None, None, None, latch],
        on_call=tick,
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    # first notice: opened mono 1011 / wall 5000, closed on activity before the
    # second latch (call 9, mono 1099) opened the next one
    assert [how for how, _ in unparked_at] == ["activity", "ended"]
    activity_mono = unparked_at[0][1]
    assert activity_mono - 1011.0 < 40.0 and activity_mono < 1099.0
    # the second runs from mono 1099 to the exit (the wall stood still since)
    assert unparked_at[1][1] == clock["mono"] > 1099.0
    assert result.parked_wait_s == round(40.0 + (clock["mono"] - 1099.0), 3)


def test_parked_wait_s_open_stamp_survives_re_emits(tmp_path, monkeypatch):
    """A re-emitted `session-parked` (the auto-deny countdown retry, a repeat
    PermissionPrompt latch) keeps the notice's original start: the wait counts
    from the FIRST open, not the latest record.

    ABLATION: stamp `opened_mono` / `opened_wall` on every `_note_session_parked`
    call (drop its `if not notice.open` guard) and the total loses the 22 s
    before the repeat latch."""
    adapter, mux, clock, spec = _parked_timeout_adapter(tmp_path, monkeypatch, [], timeout_s=90.0)

    def tick(call_n):
        clock["mono"] += 11.0
        if call_n == 2:
            mux.screen = f"{AUTO_DENY_LINE}\n"

    adapter.watcher = _ScriptedWatcher(
        [
            _hook_event("Notification", "permission_prompt"),  # opens: mono 1011
            None,  # the countdown retry re-emits with `auto_deny_at`
            _hook_event("Notification", "permission_prompt"),  # a repeat latch: mono 1033
        ],
        on_call=tick,
    )
    result = adapter.wait_for_completion(_dev_handle(), spec)
    parked = _journaled(adapter, "session-parked")
    assert len(parked) == 3
    assert "auto_deny_at" in parked[1]
    assert len(_journaled(adapter, "session-unparked")) == 1
    assert result.parked_wait_s == round(clock["mono"] - 1011.0, 3)


def test_parked_wait_s_zero_when_never_parked(tmp_path, monkeypatch):
    """A session that never opened a parked notice carries 0.0."""
    adapter, _, _, spec = _parked_timeout_adapter(tmp_path, monkeypatch, [])
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert result.parked_wait_s == 0.0


def test_idle_prompt_latch_journals_no_parked_notice(tmp_path, monkeypatch):
    """Only a PermissionPrompt opens the notice: an IdlePrompt latch (claude sends
    one ~60 s after every finished turn) journals nothing and reads no screen."""
    adapter, mux, _, spec = _parked_timeout_adapter(
        tmp_path, monkeypatch, [_hook_event("Notification", "idle_prompt")]
    )
    adapter.wait_for_completion(_dev_handle(), spec)
    assert _journaled(adapter, "session-parked") == []
    assert _journaled(adapter, "session-unparked") == []
    assert mux.captures == ["@1"]  # the timeout's own look only


def _approved_latch_run(tmp_path, monkeypatch, *, approved):
    """A PermissionPrompt latch naming a transcript, then silence past the 40 s
    stall grace (11 s per idle tick, a heartbeat every 30 s). `approved` writes
    to the transcript on the second watcher call, after the latch: the prompt
    was answered and the CLI is working again."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    adapter.journal = _FakeJournal()
    clock = _frozen_stall_clock(monkeypatch)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    script = [_hook_event("Notification", "permission_prompt", transcript_path=str(transcript))]

    class _Watcher:
        calls = 0

        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            self.calls += 1
            if approved and self.calls == 2:
                _grow(transcript, b'{"type":"assistant"}\n')
            if script:
                return script.pop(0)
            clock["t"] += 11.0
            return None

    adapter.watcher = _Watcher()
    return adapter, mux, adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))


def test_activity_unpark_clears_a_permission_latch_the_transcript_moved_past(tmp_path, monkeypatch):
    """An approved prompt (a transcript write after the latch) followed by a
    silent stretch is a working session gone quiet, not a parked one: the
    notice closes on the activity and takes the latch with it, so the stall
    gate sends its wake nudges and the session ends an ordinary stall (DW-594).

    ABLATION: drop the latch clearing beside `_note_session_unparked(...,
    "activity")` and this ends `stalled` + `parked` with no nudge sent."""
    adapter, mux, result = _approved_latch_run(tmp_path, monkeypatch, approved=True)
    assert [e["how"] for e in _journaled(adapter, "session-unparked")] == ["activity"]
    assert (result.status, result.parked) == ("stalled", False)
    assert result.parked_evidence is None
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2


def test_an_unmoved_permission_latch_still_parks_the_stall(tmp_path, monkeypatch):
    """No transcript write after the latch: the prompt is still unanswered, so
    the heartbeat samples leave the notice open and the latch set, and the stall
    gate withholds the nudge and ends the session `stalled` + `parked`."""
    adapter, mux, result = _approved_latch_run(tmp_path, monkeypatch, approved=False)
    assert [e["how"] for e in _journaled(adapter, "session-unparked")] == ["ended"]
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == "Notification(permission_prompt) -> PermissionPrompt"
    assert _stall_nudges(mux) == []


def test_a_failed_transcript_stat_leaves_the_permission_latch(tmp_path, monkeypatch):
    """The transcript grows between its first sample and the latch, then cannot
    be stat'ed: `idle.last_key` is still the pre-latch sample, which differs
    from the latch's key though the prompt still waits. A failed stat is no
    sample, so the notice stays open, the latch stays set, and the stall gate
    withholds the nudge and ends the session `stalled` + `parked`.

    ABLATION: compare `idle.last_key` without the `sampled` gate and the notice
    closes on `activity`, the latch goes with it and both nudges are sent."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = 40.0
    adapter._stall_nudges = 2
    adapter._window_alive = lambda handle: True
    adapter.journal = _FakeJournal()
    clock = _frozen_stall_clock(monkeypatch)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')

    class _Watcher:
        calls = 0

        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            self.calls += 1
            if self.calls == 1:  # names the transcript: its first sample
                return _hook_event("SessionStart", transcript_path=str(transcript))
            if self.calls == 2:
                _grow(transcript, b'{"type":"assistant"}\n')
                return _hook_event(
                    "Notification", "permission_prompt", transcript_path=str(transcript)
                )
            if self.calls == 3:
                transcript.unlink()
            clock["t"] += 11.0
            return None

    adapter.watcher = _Watcher()
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert [e["how"] for e in _journaled(adapter, "session-unparked")] == ["ended"]
    assert (result.status, result.parked) == ("stalled", True)
    assert _stall_nudges(mux) == []


def test_capture_pane_argv_reads_the_visible_screen(monkeypatch, force_tmux_backend):
    """`capture-pane -p -t <window>`: the visible screen to stdout, no `-S`/`-E`
    scrollback range — the question is what is on screen NOW (DW-350)."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=f"{BYPASS_FOOTER}\n", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake_run)
    assert get_multiplexer().capture_pane("@7") == BYPASS_FOOTER
    assert calls == [["tmux", "-u", "capture-pane", "-p", "-t", "@7"]]


def _scripted_tmux(monkeypatch, stdout):
    """Fake the tmux subprocess seam: every call answers `stdout`; returns the argv log."""
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux_base.time, "sleep", lambda _s: None)
    return calls


def test_pane_target_pins_the_launched_pane_by_id(monkeypatch, force_tmux_backend):
    """#948: the window's pane id, composed under the window id, so a later
    operator split (the new ACTIVE pane) is not what a nudge addresses."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "0 %9\n")
    assert get_multiplexer().pane_target("@7") == "@7.%9"
    assert calls == [["tmux", "-u", "list-panes", "-t", "@7", "-F", "#{pane_index} #{pane_id}"]]


def test_pane_target_pins_the_first_pane_not_an_operator_split(monkeypatch, force_tmux_backend):
    """#948: an operator who splits the window before the pin makes the split
    the active pane; the launched pane keeps the lowest index, so that is the
    one pinned. Ablation: pin the active (or last listed) pane and this fails."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    _scripted_tmux(monkeypatch, "1 %10\n0 %9\n")
    assert get_multiplexer().pane_target("@7") == "@7.%9"


def test_pane_target_of_a_dead_window_raises(monkeypatch, force_tmux_backend):
    """display-message on a dead window exits 0 with empty output: no pin."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    _scripted_tmux(monkeypatch, "")
    with pytest.raises(tmux_base.TmuxError, match="no pane id"):
        get_multiplexer().pane_target("@7")


def test_send_text_refuses_a_pane_in_mode(monkeypatch, force_tmux_backend):
    """#949: copy/clock mode would swallow the keys, so nothing is typed and the
    send raises — every nudge site counts that as not delivered."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "1\n")
    with pytest.raises(MultiplexerError, match="pane mode"):
        get_multiplexer().send_text("@7.%9", "go on")
    assert [c for c in calls if "send-keys" in c] == []


def test_send_text_types_into_a_pane_not_in_mode(monkeypatch, force_tmux_backend):
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "0\n")
    get_multiplexer().send_text("@7.%9", "go on")
    assert calls == [
        ["tmux", "-u", "display-message", "-p", "-t", "@7.%9", "#{pane_in_mode}"],
        ["tmux", "-u", "send-keys", "-t", "@7.%9", "-l", "go on"],
        ["tmux", "-u", "send-keys", "-t", "@7.%9", "Enter"],
    ]


def test_send_keys_presses_named_keys_without_l_or_enter(monkeypatch, force_tmux_backend):
    """#855: one `send-keys -t <pane> <key>` per key, looked up as a key name (no
    `-l`) and nothing appended — Escape alone must not become Escape + Enter.
    Ablation: reuse send_text's `-l` + trailing Enter and this fails."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "0\n")
    get_multiplexer().send_keys("@7.%9", "Escape")
    assert calls == [
        ["tmux", "-u", "display-message", "-p", "-t", "@7.%9", "#{pane_in_mode}"],
        ["tmux", "-u", "send-keys", "-t", "@7.%9", "Escape"],
    ]


def test_send_keys_refuses_a_pane_in_mode(monkeypatch, force_tmux_backend):
    """#949's refusal holds for named keys too: a mode would read Enter or Escape
    as mode keys (Escape leaves copy mode), so nothing is pressed.
    Ablation: drop the `#{pane_in_mode}` check and a key is pressed."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "1\n")
    with pytest.raises(MultiplexerError, match="pane mode"):
        get_multiplexer().send_keys("@7.%9", "Enter")
    assert [c for c in calls if "send-keys" in c] == []


def _sequenced_tmux(monkeypatch, *replies):
    """Like `_scripted_tmux`, but the Nth call answers ``replies[N]`` (a
    TmuxError-raising nonzero exit when the reply is None)."""
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        reply = replies[len(calls) - 1]
        if reply is None:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no server")
        return subprocess.CompletedProcess(argv, 0, stdout=reply, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux_base.time, "sleep", lambda _s: None)
    return calls


@pytest.mark.parametrize("send", ["text", "keys"])
def test_a_pane_mode_refusal_names_the_mode_and_the_way_out(monkeypatch, force_tmux_backend, send):
    """A user config whose `run` fails at server start leaves the first task
    window in view-mode; the refusal is what the nudge crumb and the TUI answer
    show, so it names the mode and how to leave it — read only once refused.
    Ablation: raise the bare refusal and the mode and `press q` go missing."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _sequenced_tmux(monkeypatch, "1\n", "view-mode\n")
    mux = get_multiplexer()
    with pytest.raises(MultiplexerError) as caught:
        mux.send_text("@7.%9", "go on") if send == "text" else mux.send_keys("@7.%9", "Enter")
    assert "is in a pane mode (view-mode);" in str(caught.value)
    assert "press q in that window to leave the mode" in str(caught.value)
    assert calls == [
        ["tmux", "-u", "display-message", "-p", "-t", "@7.%9", "#{pane_in_mode}"],
        ["tmux", "-u", "display-message", "-p", "-t", "@7.%9", "#{pane_mode}"],
    ]


@pytest.mark.parametrize("mode_reply", [None, "\n", "#{pane_mode}\n", "1\n"])
def test_a_pane_mode_refusal_stays_unnamed_without_a_mode_name(
    monkeypatch, force_tmux_backend, mode_reply
):
    """An unreadable mode probe, or a reply that is no mode name (an unexpanded
    format), still refuses — unnamed, never with the reply pasted in."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _sequenced_tmux(monkeypatch, "1\n", mode_reply)
    with pytest.raises(MultiplexerError, match=r"is in a pane mode; not pressing keys in it"):
        get_multiplexer().send_keys("@7.%9", "Escape")
    assert [c for c in calls if "send-keys" in c] == []


@pytest.mark.parametrize("keys", [("y",), ("C-c",), ("Enter", "q"), ("go on",)])
def test_send_keys_refuses_a_key_outside_the_allowed_set(monkeypatch, force_tmux_backend, keys):
    """Only Enter and Escape: anything else is refused before tmux is asked
    anything, so a mixed list presses none of its keys.
    Ablation: drop the ALLOWED_KEYS check and the key is pressed."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    calls = _scripted_tmux(monkeypatch, "0\n")
    with pytest.raises(MultiplexerError, match="refusing to send keys"):
        get_multiplexer().send_keys("@7.%9", *keys)
    assert calls == []


def test_the_seam_default_send_keys_raises_the_seam_error():
    """`TerminalMultiplexer.send_keys` is non-abstract so released backends keep
    loading; its default refuses, which the answer path reads as "not sent"."""
    from bmad_loop.adapters.multiplexer import TerminalMultiplexer

    with pytest.raises(MultiplexerError, match="cannot send named keys"):
        TerminalMultiplexer.send_keys(object(), "@1", "Enter")  # type: ignore[arg-type]


class _PinningMux(_LaunchingUnitMux):
    def __init__(self, pin):
        super().__init__()
        self.pin = pin
        self.piped: list[str] = []

    def pipe_pane(self, window_id, log_file):
        self.piped.append(window_id)

    def pane_target(self, window_id):
        if isinstance(self.pin, Exception):
            raise self.pin
        return f"{window_id}.{self.pin}"


def test_start_session_pins_the_launched_pane(tmp_path):
    # The log tee follows the pin too: a window target is the active pane,
    # which a hook's split would be. Ablation: pipe before pinning, or pipe the
    # window id, and the tee lands on the window.
    mux = _PinningMux("%9")
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    handle = adapter.start_session(_dev_spec(tmp_path))
    assert (handle.native_id, handle.pane_target) == ("@1", "@1.%9")
    assert mux.piped == ["@1.%9"]
    assert _lifecycle_events(adapter, "pane-pin-failed") == []


def test_a_failed_pin_falls_back_to_the_window_and_says_so(tmp_path):
    mux = _PinningMux(MultiplexerError("gone"))
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    handle = adapter.start_session(_dev_spec(tmp_path))
    assert handle.pane_target is None
    assert mux.piped == ["@1"]
    crumbs = _lifecycle_events(adapter, "pane-pin-failed")
    assert [(c["window"], c["error"]) for c in crumbs] == [("@1", "MultiplexerError: gone")]


def test_stall_nudge_and_screen_read_address_the_pinned_pane(tmp_path, monkeypatch):
    """#948 end to end through the wait loop: both the parked-prompt screen read
    and the nudge go to the pinned pane, not the window's active pane."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [], nudges=1)
    handle = dataclasses.replace(_dev_handle(), pane_target="@1.%9")
    result = adapter.wait_for_completion(handle, _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert mux.sent == [("@1.%9", generic.STALL_NUDGE_TEXT)]
    assert set(mux.captures) == {"@1.%9"}


# --- BMAD v7 ticket contract: success_statuses / fallback_result_dirs ---
#
# A v7 ticket session is always pinned to its plan (`expected_spec`, attempt one
# included: `tickets.py find` names the plan before dispatch). A build finishes the
# plan at `built`, so the tickets engine hands `success_statuses=("built",)`; a
# build that cannot resolve its ticket HALTs into the initiative folder, which the
# engine names through `fallback_result_dirs`. Every v6 session keeps the defaults
# (`("done",)`, `()`), so each test below also pins the v6 answer.

# A whole-second launch floor, so `older`/`newer` mtimes clear every filesystem's
# granularity (see `_MTIME_TICK_NS`).
_V7_LAUNCH_NS = 1_700_000_000 * 10**9

_BUILT_PLAN = (
    "---\nticket: 7\nstatus: built\nbaseline_revision: abc123\n"
    "followup_review_recommended: true\n---\n\n# Plan\n\n"
    "## Auto Run Result\n\nStatus: built\nBuilt the ticket.\n"
)
_MARKERLESS_BUILT_PLAN = (
    "---\nticket: 7\nstatus: built\nbaseline_revision: abc123\n---\n\n# Plan\n\nBuilt.\n"
)
_UNTOUCHED_PLAN = "---\nticket: 7\nstatus: ready-for-dev\n---\n\n# Plan\n\nNot started.\n"
_FALLBACK_BLOCKED = (
    "---\nstatus: blocked\n---\n\n# BMad Build Auto Result\n\n"
    "Status: blocked\nBlocking condition: could not resolve ticket 7\n"
)


def _v7_write(path: Path, body: str, *, after_launch: bool = True) -> Path:
    """Write ``body`` to ``path`` with an mtime one second after (or before) the
    v7 test launch floor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    ns = _V7_LAUNCH_NS + (10**9 if after_launch else -(10**9))
    os.utime(path, ns=(ns, ns))
    return path


def _v7_handle() -> SessionHandle:
    return _dev_handle(launched_ns=_V7_LAUNCH_NS)


def _v7_initiative(tmp_path) -> Path:
    return tmp_path / "_bmad-output" / "initiatives" / "init-a"


def _ticket_spec(
    tmp_path,
    plan: Path,
    *,
    success: tuple[str, ...] = ("built",),
    fallback_dirs: tuple[Path, ...] = (),
) -> SessionSpec:
    """A dev SessionSpec pinned to a v7 ticket plan, as the tickets engine threads it."""
    return dataclasses.replace(
        _dev_spec(tmp_path),
        expected_spec=str(plan),
        success_statuses=success,
        fallback_result_dirs=fallback_dirs,
    )


def test_known_plan_readback_on_attempt_one(tmp_path, monkeypatch):
    """Attempt one of a ticket is already pinned to its plan. A plan at `built`
    carrying its marker synthesizes `built` with no escalation, and the threaded
    `success_statuses` carries `followup_review_recommended` (a successful exit).
    Under the v6 default the marker alone still makes the plan terminal, so it
    synthesizes too, but `built` is no success there and the flag is not carried.

    Marker-less, only the frontmatter can end the session: `built` is a
    frontmatter candidate (dead-window single sighting) under `("built",)` and not
    one at all under the default, which never treated `built` as terminal."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    plan = _v7_write(_v7_initiative(tmp_path) / "plans" / "plan-7-foo.md", _BUILT_PLAN)

    rj = adapter._result_json(_v7_handle(), _ticket_spec(tmp_path, plan), wait=False)
    assert rj is not None
    assert rj["status"] == "built"
    assert rj["escalations"] == []
    assert rj["spec_file"] == str(plan)
    assert rj["story_key"] == "3-1"
    assert rj["followup_review_recommended"] is True

    v6 = _ticket_spec(tmp_path, plan, success=("done",))
    rj = adapter._result_json(_v7_handle(), v6, wait=False)
    assert rj is not None and rj["status"] == "built" and rj["escalations"] == []
    assert "followup_review_recommended" not in rj

    _v7_write(plan, _MARKERLESS_BUILT_PLAN)
    sr = adapter._synth_result(
        _v7_handle(), _ticket_spec(tmp_path, plan), wait=False, dead_window=True
    )
    assert sr is not None and sr.result_json is not None
    assert sr.result_json["status"] == "built"
    assert sr.result_json["synthesized_from_frontmatter"] is True
    assert sr.result_json["escalations"] == []

    assert adapter._synth_result(_v7_handle(), v6, wait=False, dead_window=True) is None


# What `SweepEngine._result_name_pattern_for` hands a parallel worker of bundle
# `dw-a`: its plan slug is `dw-a-bundle`.
_WORKER_A_PATTERN = r"(?:plan-|bmad-build-auto-result-)dw-a-bundle(?:-[0-9]+)?\.md"


def test_result_name_pattern_binds_the_scan_to_the_named_plan(tmp_path, monkeypatch):
    """A parallel sweep worker's first-attempt read-back scans the initiative
    folder its sibling workers also write their plans to. Bound by
    `result_name_pattern`, the scan passes over a sibling's newer plan
    (`dw-a-2`'s, whose key extends this bundle's) and reads back this session's
    own; with no plan of its own the read is empty, never the sibling's. The
    marker-less frontmatter rescue is bound the same way. Unbound, the scan takes
    the newest plan, the sibling's: the hazard the bind closes.
    Ablation (performed): drop the `name_pattern=` argument from the marker
    scan in `_synth_result` -> FAILED (the sibling's plan is read back); drop it
    from `_frontmatter_fallback` -> FAILED (the sibling's marker-less plan is
    synthesized)."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    folder = tmp_path / "impl"
    own = _v7_write(folder / "plan-dw-a-bundle.md", _BUILT_PLAN)
    sibling = _v7_write(folder / "plan-dw-a-2-bundle.md", _BUILT_PLAN)
    newer = _V7_LAUNCH_NS + 2 * 10**9
    os.utime(sibling, ns=(newer, newer))
    unbound = dataclasses.replace(_dev_spec(tmp_path), success_statuses=("built",))
    bound = dataclasses.replace(unbound, result_name_pattern=_WORKER_A_PATTERN)

    rj = adapter._result_json(_v7_handle(), bound, wait=False)
    assert rj is not None and rj["spec_file"] == str(own)
    rj = adapter._result_json(_v7_handle(), unbound, wait=False)
    assert rj is not None and rj["spec_file"] == str(sibling)

    own.unlink()
    assert adapter._result_json(_v7_handle(), bound, wait=False) is None

    _v7_write(sibling, _MARKERLESS_BUILT_PLAN)
    assert adapter._synth_result(_v7_handle(), bound, wait=False, dead_window=True) is None
    sr = adapter._synth_result(_v7_handle(), unbound, wait=False, dead_window=True)
    assert sr is not None and sr.result_json is not None
    assert sr.result_json["spec_file"] == str(sibling)


def test_result_name_pattern_accepts_the_collision_suffix_and_fallback(tmp_path, monkeypatch):
    """The bind accepts build-auto's own names for the slug it was told: the
    `-<n>` collision suffix of the plan and the no-plan fallback result."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    folder = tmp_path / "impl"
    bound = dataclasses.replace(
        _dev_spec(tmp_path), success_statuses=("built",), result_name_pattern=_WORKER_A_PATTERN
    )
    suffixed = _v7_write(folder / "plan-dw-a-bundle-2.md", _BUILT_PLAN)
    rj = adapter._result_json(_v7_handle(), bound, wait=False)
    assert rj is not None and rj["spec_file"] == str(suffixed)

    suffixed.unlink()
    fallback = _v7_write(folder / "bmad-build-auto-result-dw-a-bundle.md", _FALLBACK_BLOCKED)
    rj = adapter._result_json(_v7_handle(), bound, wait=False)
    assert rj is not None and rj["status"] == "blocked"
    assert fallback.exists()


def test_fallback_dirs_only_prefixed_files(tmp_path, monkeypatch):
    """The owed plan is untouched (pre-launch, non-terminal, no marker), so the
    read-back probes `fallback_result_dirs` for the skill's no-spec fallback, by
    NAME only: a `bmad-build-auto-result-*` file written after launch is this
    session's HALT and synthesizes as a blocked escalation. A foreign spec in the
    same folder carries a real marker and a terminal status and is never read
    (#261) — without the prefixed file the answer is None, not the foreign spec.

    Also pinned: a prefixed file older than launch is not this session's; a
    RELATIVE fallback dir rebases on `spec.cwd`, not the process cwd; an empty
    `fallback_result_dirs` (every v6 session) never probes; and a plan that IS a
    terminal frontmatter candidate is never second-guessed by the probe.

    Ablation, performed: probing with `devcontract.find_result_artifact` (every
    marker-carrying `*.md`) instead of `find_fallback_result_artifact` adopts the
    foreign `spec-other.md` and fails the "without (b)" assertion; dropping the
    `not is_frontmatter_candidate(...)` guard trips the boom below."""
    adapter, _ = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    initiative = _v7_initiative(tmp_path)
    plan = _v7_write(initiative / "plans" / "plan-7-foo.md", _UNTOUCHED_PLAN, after_launch=False)
    foreign = _v7_write(initiative / "spec-other.md", _FOREIGN_DONE)

    # Without the prefixed file: the foreign marker spec is never adopted.
    spec = _ticket_spec(tmp_path, plan, fallback_dirs=(initiative,))
    assert adapter._result_json(_v7_handle(), spec, wait=False) is None
    assert adapter._synth_result(_v7_handle(), spec, wait=False, dead_window=True) is None

    # A prefixed file from before launch belongs to some earlier session.
    fallback = _v7_write(
        initiative / "bmad-build-auto-result-x.md", _FALLBACK_BLOCKED, after_launch=False
    )
    assert adapter._result_json(_v7_handle(), spec, wait=False) is None

    # Written after launch: this session's HALT.
    _v7_write(fallback, _FALLBACK_BLOCKED)
    rj = adapter._result_json(_v7_handle(), spec, wait=False)
    assert rj is not None
    assert rj["status"] == "blocked"
    assert rj["spec_file"] == str(fallback)
    (esc,) = rj["escalations"]
    assert esc["type"] == "blocked"
    assert esc["spec_file"] == str(fallback) != str(foreign)

    # A relative entry resolves against spec.cwd, never the process cwd.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    relative = _ticket_spec(tmp_path, plan, fallback_dirs=(initiative.relative_to(tmp_path),))
    rj = adapter._result_json(_v7_handle(), relative, wait=False)
    assert rj is not None and rj["spec_file"] == str(fallback)

    # v6: no fallback dirs, no probe — the prefixed file outside the owed path is
    # invisible, exactly as before.
    v6 = _ticket_spec(tmp_path, plan, success=("done",))
    assert adapter._result_json(_v7_handle(), v6, wait=False) is None
    assert adapter._synth_result(_v7_handle(), v6, wait=False, dead_window=True) is None

    # The plan carries a terminal frontmatter: the plan is the answer, the
    # fallback folder is never probed.
    _v7_write(plan, _MARKERLESS_BUILT_PLAN)

    def boom(*a, **k):
        raise AssertionError("fallback dirs must not be probed while the plan is terminal")

    monkeypatch.setattr(generic.devcontract, "find_fallback_result_artifact", boom)
    sr = adapter._synth_result(_v7_handle(), spec, wait=False, dead_window=True)
    assert sr is not None and sr.result_json is not None
    assert sr.result_json["status"] == "built"
    assert sr.result_json["spec_file"] == str(plan)


def test_post_kill_rescue_honors_success_statuses(tmp_path):
    """Dead window, plan at `built` with a consistent marker: a ticket session
    (`success_statuses=("built",)`) lost its Stop after finishing, so it is
    rescued exactly like a v6 `done`. Under the default `("done",)` the same
    artifact is no successful terminal and the original verdict stands.

    Ablation, performed: reverting the rescue gate to
    `rj.get("status") == devcontract.DONE` keeps the stall verdict for the
    `built` case and fails the first assertion."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._window_alive = lambda handle: False
    plan = _v7_write(_v7_initiative(tmp_path) / "plans" / "plan-7-foo.md", _BUILT_PLAN)

    result = adapter._post_kill_reconcile(_v7_handle(), _ticket_spec(tmp_path, plan), _unvouched())
    assert result.status == "completed"
    assert result.result_json["status"] == "built"
    assert result.result_json["post_kill_reconciled"] is True
    assert result.session_id == "sess"

    original = _unvouched()
    v6 = _ticket_spec(tmp_path, plan, success=("done",))
    assert adapter._post_kill_reconcile(_v7_handle(), v6, original) is original


def test_observe_tick_ignores_success_status(tmp_path):
    """#276 M2 under the ticket contract: a plan moving from its launch
    `in-review` to `built` reaches a successful terminal, which is the Stop
    harvest's business, so no transition is recorded. Under the v6 default
    `built` is just another non-terminal token and IS recorded, unchanged."""
    for success, expected in ((("built",), None), (("done",), "built")):
        sub = tmp_path / success[0]
        sub.mkdir()
        adapter, impl = make_dev_adapter(sub)
        plan = impl / "plan-7-foo.md"
        plan.write_text("---\nstatus: in-review\n---\n\n# Plan\n", encoding="utf-8")
        snap = dataclasses.replace(_snap(plan), fm_status="in-review")
        plan.write_text("---\nstatus: built\n---\n\n# Plan\n\nBuilt.\n", encoding="utf-8")
        spec = dataclasses.replace(
            _dev_spec(sub), role="review", spec_snapshot=snap, success_statuses=success
        )

        adapter._observe_tick(_dev_handle(), spec)

        crumbs = _lifecycle_events(adapter, "spec-status-transition-observed")
        if expected is None:
            assert adapter._fm_transition_obs == {}
            assert crumbs == []
        else:
            assert adapter._fm_transition_obs == {"3-1-dev-1": expected}
            (crumb,) = crumbs
            assert crumb["status"] == expected


@pytest.mark.parametrize("known_spec", [False, True], ids=["scan", "known-spec"])
def test_synthesize_from_threads_plan_halt_and_success_statuses(tmp_path, monkeypatch, known_spec):
    """`_synthesize_from` hands `synthesize_result` the session's plan-halt leg
    (`BMAD_LOOP_PLAN_HALT`) on the scan and known-spec paths, not only on the
    stories read-back. A marker-carrying plan at `ready-for-dev` synthesizes the
    `plan_halt` marker only with the env set; a marker-less one is a terminal
    frontmatter candidate only with it set, and without it is non-terminal."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    plan = impl / "spec-3-1-foo.md"

    def make_spec(halt: bool) -> SessionSpec:
        spec = _dev_spec(tmp_path)
        if known_spec:
            spec = dataclasses.replace(spec, expected_spec=str(plan))
        if halt:
            spec.env["BMAD_LOOP_PLAN_HALT"] = "1"
        return spec

    plan.write_text(
        "---\nstatus: ready-for-dev\nbaseline_revision: abc123\n---\n\n# Plan\n\n"
        "## Auto Run Result\n\nStatus: ready-for-dev\nPlanned.\n",
        encoding="utf-8",
    )
    rj = adapter._result_json(_dev_handle(), make_spec(True), wait=False)
    assert rj is not None and rj["plan_halt"] is True and rj["escalations"] == []
    rj = adapter._result_json(_dev_handle(), make_spec(False), wait=False)
    assert rj is not None and "plan_halt" not in rj

    plan.write_text(
        "---\nstatus: ready-for-dev\nbaseline_revision: abc123\n---\n\n# Plan\n\nPlanned.\n",
        encoding="utf-8",
    )
    sr = adapter._synth_result(_dev_handle(), make_spec(True), wait=False, dead_window=True)
    assert sr is not None and sr.result_json is not None
    assert sr.result_json["plan_halt"] is True
    assert sr.result_json["synthesized_from_frontmatter"] is True
    assert (
        adapter._synth_result(_dev_handle(), make_spec(False), wait=False, dead_window=True) is None
    )


# ------------------------------------------ usage-limit quota wait (DW-396)
#
# Claude Code behind a session-window limit waits for the reset and continues by
# itself, repainting its pane the whole time, so the stall timer never fires
# while `session_timeout_min` keeps counting. While the visible pane shows the
# wait line and the transcript is idle, the session timeout is frozen and the
# stall nudge held; transcript movement ends the wait; the cap ends the session
# stalled + parked with the usage evidence. Never a completion path.

QUOTA_SCREEN = f"\x1b[2m{USAGE_SESSION_LINE}\x1b[0m\r\n\r\n❯ \r\n"


class _Quota:
    """One quota-wait fixture: the adapter and every handle a test steers."""

    def __init__(self, adapter, mux, impl, log, transcript, clock, heartbeats):
        self.adapter = adapter
        self.mux = mux
        self.impl = impl
        self.log = log
        self.transcript = transcript
        self.clock = clock
        self.heartbeats = heartbeats

    def wait_evidence(self) -> str:
        pattern = self.adapter.profile.usage_wait_patterns[0]
        return f"pane matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"

    def quota_kinds(self) -> list[str]:
        return [e["kind"] for e in self.adapter.journal.entries if e["kind"].startswith("quota-")]

    def finish_spec(self) -> None:
        """The skill's terminal spec, so the next Stop completes the session."""
        (self.impl / "spec-3-1-foo.md").write_text(
            "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n",
            encoding="utf-8",
            newline="",
        )


# The local "now" the wait line's `resets 7:20pm` resolves against in these
# tests (#610): one minute before the reset, inside every cap below, so the
# reset-beyond-cap rule never skips a wait a test means to open.
QUOTA_NOW = datetime(2026, 10, 25, 19, 19, tzinfo=timezone.utc)
QUOTA_RESETS = "2026-10-25T19:20:00+00:00"


def _quota_adapter(tmp_path, monkeypatch, *, screen=QUOTA_SCREEN, grace=600.0, now=QUOTA_NOW):
    """A claude dev adapter over a `_UnitMux` showing `screen`, a fake journal,
    a pane log, a transcript, captured heartbeats, independently steerable
    monotonic/wall clocks and a pinned local `now` for the reset parse."""
    monkeypatch.setattr(generic, "_local_now", lambda: now)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux(screen=screen)
    adapter, impl = make_dev_adapter(tmp_path, mux=mux)
    adapter._stall_grace_s = grace
    adapter._idle_threshold_s = grace
    adapter._window_alive = lambda handle: True
    adapter.journal = _FakeJournal()
    log = _pane_log(adapter, "3-1-dev-1", 0)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    clock = {"mono": 1000.0, "wall": 5000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["mono"])
        time = staticmethod(lambda: clock["wall"])
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    heartbeats: list[dict] = []
    adapter._write_heartbeat = lambda task_id, payload: heartbeats.append(payload)
    return _Quota(adapter, mux, impl, log, transcript, clock, heartbeats)


def _quota_spec(tmp_path, *, timeout_s=300.0, cap_s=3600.0) -> SessionSpec:
    return dataclasses.replace(_dev_spec(tmp_path), timeout_s=timeout_s, quota_wait_max_s=cap_s)


def _drive_quota(q, spec, *, events=None, script=None, step=None, repaint=True, max_calls=500):
    """Call 1 answers a SessionStart naming the transcript (the idle baseline at
    mono 1000). Every later call first advances both clocks by `step(call_n)`
    (default: one heartbeat interval), repaints the pane when `repaint` (the
    countdown keeps the stall re-arm firing, as in the field), runs
    `script(call_n)`, then answers `events[call_n]` or None. A loop that outlives
    `max_calls` fails the test instead of hanging it.

    The admission timeline every test below shares: heartbeats land at mono
    1000 (no transcript yet), 1030, 1060 and 1090; the 1090 one (iteration 5)
    reads 90 s of idle and admits the wait."""
    events = dict(events or {})
    events.setdefault(1, _session_start("3-1-dev-1", str(q.transcript)))

    def on_call(call_n):
        if call_n > max_calls:
            raise AssertionError(f"wait loop still running after {max_calls} ticks")
        if call_n >= 2:
            dt = step(call_n) if step is not None else generic.HEARTBEAT_INTERVAL_S
            q.clock["mono"] += dt
            q.clock["wall"] += dt
            if repaint:
                _grow(q.log, "\r⠋".encode())
        if script is not None:
            script(call_n)

    class _Watcher:
        calls = 0

        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            self.calls += 1
            on_call(self.calls)
            return events.get(self.calls)

    q.adapter.watcher = _Watcher()
    return q.adapter.wait_for_completion(_dev_handle(), spec)


def _assistant_line() -> bytes:
    return b'{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}\n'


def test_quota_wait_freezes_the_session_timeout(tmp_path, monkeypatch):
    """The DW-396 incident, end to end: a 300 s session sits behind the session
    limit from mono 1090 (210 s left) until the CLI continues at 1570, well past
    the original deadline (1300). The frozen timeout does not fire; the
    transcript moving ends the wait (`transcript-active`) and the session
    completes on its Stop, carrying the 480 s it waited.

    Ablation: drop the per-tick freeze and this times out at mono 1300."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n == 20:
            _grow(q.transcript, _assistant_line())  # the reset passed: it continued
        if call_n == 21:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={21: _stop_event("3-1-dev-1", "sess", str(q.transcript))},
        script=script,
    )
    assert result.status == "completed"
    assert result.quota_wait_s == 480.0  # mono 1090 → 1570
    assert result.usage_limited is None  # it continued: not a usage-limited verdict
    assert q.mux.sent == []
    assert _lifecycle_events(q.adapter, "timeout-fired") == []
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]
    started, ended = (e for e in q.adapter.journal.entries if e["kind"].startswith("quota-"))
    assert started == {
        "kind": "quota-wait-started",
        "task_id": "3-1-dev-1",
        "remaining_s": 210.0,
        "waited_s": 0.0,
        "cap_s": 3600.0,
        "resets_at": QUOTA_RESETS,
    }
    assert ended == {
        "kind": "quota-wait-ended",
        "task_id": "3-1-dev-1",
        "waited_s": 480.0,
        "total_s": 480.0,
        "how": "transcript-active",
    }
    (crumb,) = _lifecycle_events(q.adapter, "quota-wait-started")
    assert crumb["evidence"] == q.wait_evidence()  # the pane line stays in the crumb


def test_quota_wait_freezes_on_every_tick_not_only_heartbeats(tmp_path, monkeypatch):
    """A wait admitted with 30 s left (under one heartbeat interval), then 5 s
    ticks: the freeze must re-base the deadline on EVERY tick. One applied only on
    heartbeats would leave the admission tick's deadline (mono 1120) standing
    until the next heartbeat, which the timeout check at mono 1120 reaches
    first. Here the wait runs on to its 200 s cap instead: stalled + parked, no
    timeout.

    Ablation: drop the per-tick freeze and this times out at mono 1120."""
    q = _quota_adapter(tmp_path, monkeypatch)
    result = _drive_quota(
        q,
        _quota_spec(tmp_path, timeout_s=120.0, cap_s=200.0),
        step=lambda call_n: generic.HEARTBEAT_INTERVAL_S if call_n <= 4 else 5.0,
    )
    assert _lifecycle_events(q.adapter, "timeout-fired") == []
    assert (result.status, result.parked) == ("stalled", True)
    (started,) = _lifecycle_events(q.adapter, "quota-wait-started")
    assert started["remaining_s"] == generic.QUOTA_WAIT_MIN_REMAINING_S  # 30 s, floored


def test_quota_wait_needs_an_idle_transcript(tmp_path, monkeypatch):
    """The wait line on screen but a transcript still being written (a session
    that recovered and kept working, the line still on screen): no wait, and the
    timeout fires on schedule as an ordinary one, not usage-limited (#610's
    veto exemption would otherwise pause the run for a limit long gone).

    Ablation: drop the `idle_s >= QUOTA_WAIT_IDLE_S` guard and a wait opens at
    the first heartbeat; drop the timeout path's idle test and the verdict is
    usage-limited."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n >= 2:
            _grow(q.transcript, _assistant_line())

    result = _drive_quota(q, _quota_spec(tmp_path), script=script)
    assert result.status == "timeout"
    assert result.usage_limited is None
    assert result.usage_limit_resets is None
    assert result.quota_wait_s == 0.0
    assert q.quota_kinds() == []
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []


def test_quota_wait_not_admitted_with_an_open_tool_call(tmp_path, monkeypatch):
    """An idle transcript whose last line opens a `Bash` call: the CLI is waiting
    on its own foreground tool, not on a reset, whatever the pane still shows.
    No wait; the timeout fires on schedule, and not as usage-limited: the open
    call is still a working session when the clock runs out.

    Ablation: drop the `_quota_wait_tool_open` guard and the wait opens; drop
    it from the timeout path and the verdict is usage-limited."""
    q = _quota_adapter(tmp_path, monkeypatch)
    _grow(q.transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))
    result = _drive_quota(q, _quota_spec(tmp_path))
    assert result.status == "timeout"
    assert result.usage_limited is None
    assert result.quota_wait_s == 0.0
    assert q.quota_kinds() == []


def test_quota_wait_off_when_cap_is_zero(tmp_path, monkeypatch):
    """`quota_wait_max_s = 0` (the raw SessionSpec default; the engine passes
    `limits.quota_wait_max_min * 60`): today's behaviour. The timeout fires on
    schedule, nothing is captured for admission (the one capture is the
    timeout-fired path's), and the heartbeat carries no quota fields."""
    q = _quota_adapter(tmp_path, monkeypatch)
    result = _drive_quota(q, _quota_spec(tmp_path, cap_s=0.0))
    assert result.status == "timeout"
    assert result.usage_limited == q.wait_evidence()  # S1's look at the timeout
    assert q.mux.captures == ["@1"]
    assert q.quota_kinds() == []
    assert all("quota_waiting" not in hb and "quota_wait_s" not in hb for hb in q.heartbeats)


@pytest.mark.parametrize("clock_kind", ["monotonic", "wall-suspend"])
def test_quota_wait_cap_ends_parked_with_usage_evidence(tmp_path, monkeypatch, clock_kind):
    """A reset that never comes: at the 600 s cap the session ends stalled +
    parked with the wait line as both evidences, never completed and never
    `timeout`. The cap is bounded on BOTH clocks: in the suspend variant the
    monotonic clock barely moves after admission while the wall clock jumps an
    hour, and the cap still fires on the wall span.

    Ablation: measure the open wait on the monotonic clock alone and the suspend
    variant never reaches its cap (the max_calls guard fails it)."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def step(call_n):
        if call_n <= 4 or clock_kind == "monotonic":
            return generic.HEARTBEAT_INTERVAL_S
        return 0.0

    def script(call_n):
        if clock_kind == "wall-suspend" and call_n == 8:
            q.clock["wall"] += 3600.0  # host suspend: monotonic frozen, wall runs

    result = _drive_quota(q, _quota_spec(tmp_path, cap_s=600.0), step=step, script=script)
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == result.usage_limited == q.wait_evidence()
    assert result.result_json is None
    assert result.quota_wait_s >= 600.0
    assert _lifecycle_events(q.adapter, "timeout-fired") == []
    (cap,) = _lifecycle_events(q.adapter, "quota-wait-cap")
    assert cap["evidence"] == q.wait_evidence()
    assert cap["cap_s"] == 600.0 and cap["waited_s"] >= 600.0
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-cap", "quota-wait-ended"]
    assert q.adapter.journal.entries[-1]["how"] == "cap"


def test_quota_wait_holds_the_stall_nudge(tmp_path, monkeypatch):
    """A silent pane (no repaint) and a 120 s grace with nudges available: once
    the wait is admitted (mono 1090), every grace expiry re-arms with no nudge and
    no park, until the CLI continues and Stops with its result.

    Ablation: drop the stall hold and the 1120 expiry parks the session through
    S1's usage gate."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)
    q.adapter._stall_nudges = 2

    def script(call_n):
        if call_n == 30:
            _grow(q.transcript, _assistant_line())
        if call_n == 31:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={31: _stop_event("3-1-dev-1", "sess", str(q.transcript))},
        script=script,
        repaint=False,
    )
    assert result.status == "completed"
    assert _stall_nudges(q.mux) == []
    assert _lifecycle_events(q.adapter, "stall-nudge-withheld") == []
    assert result.quota_wait_s > 0


@pytest.mark.parametrize(
    ("subtype", "evidence"),
    [
        ("permission_prompt", "Notification(permission_prompt) -> PermissionPrompt"),
        ("quota_auto_resume_stale", "Notification(quota_auto_resume_stale) -> QuotaPrompt"),
    ],
)
def test_quota_prompt_latch_ends_the_wait_parked(tmp_path, monkeypatch, subtype, evidence):
    """A CLI that, mid-wait, asks a human for a permission or quota decision is
    no longer going to continue by itself: the latch ends the wait (`latch`) and
    the next stall expiry parks the session on the latch's evidence.

    Ablation: drop the latch exit and the session waits on to its cap."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)
    result = _drive_quota(
        q,
        _quota_spec(tmp_path, cap_s=3600.0),
        events={7: _hook_event("Notification", subtype)},
        repaint=False,
    )
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == evidence
    assert q.mux.sent == []
    (ended,) = (e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-ended")
    assert ended["how"] == "latch"
    assert _lifecycle_events(q.adapter, "quota-wait-cap") == []


def test_permission_latch_ends_the_quota_wait_before_the_parked_notice_opens(tmp_path, monkeypatch):
    """A permission prompt mid-wait ends the quota wait BEFORE the parked notice
    opens and captures the pane for its auto-deny countdown, so the capture's
    time lands on the parked timer alone and worked time never takes it out
    twice.

    Ablation: open the notice ahead of the latch exit and the 10 s capture runs
    with the quota wait still open, reddening both assertions."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)
    seen: list[list[str]] = []

    def slow_capture(_handle):
        seen.append([e["kind"] for e in q.adapter.journal.entries])
        q.clock["mono"] += 10.0
        q.clock["wall"] += 10.0
        return None

    monkeypatch.setattr(q.adapter, "_auto_deny_at", slow_capture)
    result = _drive_quota(
        q,
        _quota_spec(tmp_path, cap_s=3600.0),
        events={7: _hook_event("Notification", "permission_prompt")},
        repaint=False,
    )
    assert seen and "quota-wait-ended" in seen[0]
    kinds = [e["kind"] for e in q.adapter.journal.entries]
    assert kinds.index("quota-wait-ended") < kinds.index("session-parked")
    (ended,) = (e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-ended")
    assert result.quota_wait_s == ended["waited_s"]
    assert result.parked_wait_s >= 10.0


def test_idle_prompt_latch_does_not_end_the_wait(tmp_path, monkeypatch):
    """claude sends `idle_prompt` ~60 s after every finished turn, including the
    one the limit ended: that latch never ends a wait, so the held stall
    expiries keep holding and the session completes once the CLI continues.

    Ablation: count IdlePrompt among QUOTA_WAIT_BLOCKING_KINDS and the next
    expiry parks the session."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)

    def script(call_n):
        if call_n == 30:
            _grow(q.transcript, _assistant_line())
        if call_n == 31:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={
            7: _hook_event("Notification", "idle_prompt"),
            31: _stop_event("3-1-dev-1", "sess", str(q.transcript)),
        },
        script=script,
        repaint=False,
    )
    assert result.status == "completed"
    assert result.parked is False
    ended = [e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-ended"]
    assert [e["how"] for e in ended] == ["transcript-active"]


def test_stop_without_result_during_quota_wait_withholds_the_stop_nudge(tmp_path, monkeypatch):
    """A result-less Stop mid-wait: the stop nudge is withheld (it could only
    reproduce the limit line), crumbed `stop-nudge-withheld` with
    `reason="quota-wait"`, and the wait goes on. A later Stop WITH a result
    completes normally.

    Ablation: drop the quota-wait branch in the Stop handler and NUDGE_TEXT is
    sent."""
    q = _quota_adapter(tmp_path, monkeypatch)
    q.adapter._stop_nudges = 1

    def script(call_n):
        if call_n == 20:
            _grow(q.transcript, _assistant_line())
        if call_n == 21:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={
            8: _stop_event("3-1-dev-1", "sess", str(q.transcript)),
            21: _stop_event("3-1-dev-1", "sess", str(q.transcript)),
        },
        script=script,
    )
    assert result.status == "completed"
    assert [text for _, text in q.mux.sent if text == generic.NUDGE_TEXT] == []
    (withheld,) = _lifecycle_events(q.adapter, "stop-nudge-withheld")
    assert withheld["reason"] == "quota-wait"
    assert withheld["nudge_due"] is True
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]


def test_pane_non_match_does_not_end_the_wait(tmp_path, monkeypatch):
    """The wait line scrolls off the visible pane mid-wait: that alone does not
    end the wait (the timeout stays frozen past the original deadline); only the
    transcript moving does."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n == 6:
            q.mux.screen = "❯ \r\n"  # the line scrolled away
        if call_n == 20:
            _grow(q.transcript, _assistant_line())
        if call_n == 21:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={21: _stop_event("3-1-dev-1", "sess", str(q.transcript))},
        script=script,
    )
    assert result.status == "completed"
    assert result.quota_wait_s == 480.0
    ended = [e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-ended"]
    assert [e["how"] for e in ended] == ["transcript-active"]


def test_heartbeat_carries_quota_wait_fields(tmp_path, monkeypatch):
    """`heartbeat.json` carries `quota_waiting` and `quota_wait_s` whenever the
    session can wait: False / 0.0 before admission, True and climbing during the
    wait (the frozen `remaining_s` holding still), False again after it with the
    cumulative total kept, while the resumed timeout counts down from the frozen
    210 s to its fire."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n >= 8:
            _grow(q.transcript, _assistant_line())  # continued, and keeps working

    result = _drive_quota(q, _quota_spec(tmp_path), script=script)
    assert result.status == "timeout"  # the resumed deadline: mono 1210 + 210
    fields = [(hb["quota_waiting"], hb["quota_wait_s"]) for hb in q.heartbeats]
    # heartbeats at mono 1000, 1030, 1060, 1090 (admitted inside this one, ahead
    # of the write), 1120, 1150, 1180, 1210 (the transcript moved: ended), 1240…
    assert fields[:3] == [(False, 0.0)] * 3
    assert fields[3] == (True, 0.0)
    assert fields[4:7] == [(True, 30.0), (True, 60.0), (True, 90.0)]
    assert set(fields[7:]) == {(False, 120.0)}
    assert [hb["remaining_s"] for hb in q.heartbeats[3:]] == [
        210.0,
        210.0,
        210.0,
        210.0,
        210.0,
        180.0,
        150.0,
        120.0,
        90.0,
        60.0,
        30.0,
    ]
    assert result.quota_wait_s == 120.0


def test_spent_wait_line_does_not_reopen_a_wait(tmp_path, monkeypatch):
    """The CLI continues after the reset (the wait ends at mono 1210), writes once,
    then goes quiet for longer than QUOTA_WAIT_IDLE_S with the old wait line still
    on screen and the local clock past its 7:20pm reset. That line is spent: it
    reopens no wait (whose reset, now read as tomorrow's, lies beyond the cap and
    would park the session) and does not label the timeout usage-limited.

    Ablation: drop the `spent` skip at admission and the session ends stalled +
    parked on `quota-wait-skipped`; drop it from the timeout path and the verdict
    is usage-limited."""
    q = _quota_adapter(tmp_path, monkeypatch)

    def script(call_n):
        if call_n == 8:
            _grow(q.transcript, _assistant_line())  # continued after the reset
            monkeypatch.setattr(
                generic, "_local_now", lambda: datetime(2026, 10, 25, 19, 25, tzinfo=timezone.utc)
            )

    result = _drive_quota(q, _quota_spec(tmp_path), script=script)
    assert result.status == "timeout"  # the resumed deadline: mono 1210 + 210
    assert result.usage_limited is None
    assert result.usage_limit_resets is None
    assert result.quota_wait_s == 120.0
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]
    assert _lifecycle_events(q.adapter, "quota-wait-skipped") == []


def test_spent_wait_line_does_not_park_a_stall(tmp_path, monkeypatch):
    """The same spent line at stall-grace expiry: the pane goes quiet after the
    CLI continued (no repaint from mono 1210), and the stall gate does not read
    the left-over line as a usage limit. The session is not parked or
    usage-limited and no nudge is withheld for it.

    Ablation: drop the `spent` skip from the stall gate and the session ends
    stalled + parked + usage-limited."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)

    def script(call_n):
        if call_n < 8:
            _grow(q.log, "\r⠋".encode())  # the countdown repaints until it continued
        if call_n == 8:
            _grow(q.transcript, _assistant_line())

    result = _drive_quota(q, _quota_spec(tmp_path, timeout_s=1000.0), script=script, repaint=False)
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]
    assert result.usage_limited is None
    assert not result.parked
    assert _lifecycle_events(q.adapter, "stall-nudge-withheld") == []


@pytest.mark.parametrize("activity", ["open-tool", "active-transcript"])
def test_working_session_stall_is_not_usage_limited(tmp_path, monkeypatch, activity):
    """A limit line left on screen by a session that recovered with no wait
    ever admitted, and a quiet pane past the grace: a silent foreground tool
    (an unanswered `Bash` call), or a transcript still being written. The
    stall gate applies the quota wait's activity tests, as the timeout does:
    the session is not parked or usage-limited (which would pause the run
    uncharged for a limit long gone) and no nudge is withheld for it.

    Ablation: drop `still_working()` from the stall gate and both cases end
    stalled + parked + usage-limited."""
    q = _quota_adapter(tmp_path, monkeypatch, grace=120.0)
    if activity == "open-tool":
        _grow(q.transcript, _tool_use("t1", "Bash", "2026-01-01T00:00:01Z"))

    def script(call_n):
        if activity == "active-transcript":
            _grow(q.transcript, _assistant_line())

    result = _drive_quota(q, _quota_spec(tmp_path, timeout_s=1000.0), script=script, repaint=False)
    assert q.quota_kinds() == []
    assert result.usage_limited is None
    assert not result.parked
    assert _lifecycle_events(q.adapter, "stall-nudge-withheld") == []


def test_fresh_wait_line_after_a_spent_one_opens_a_new_wait(tmp_path, monkeypatch):
    """A second limit after the CLI continued prints a NEW line (below the spent
    one, its own reset): that is fresh evidence, and a second wait opens on it.

    Ablation: skip every usage line once a wait has ended, rather than only the
    spent one, and the second wait never opens."""
    q = _quota_adapter(tmp_path, monkeypatch)
    second = "⎿  You've hit your session limit · resets 11:20pm"

    def script(call_n):
        if call_n == 8:
            _grow(q.transcript, _assistant_line())  # continued after the reset
            q.mux.screen = f"{USAGE_SESSION_LINE}\r\n{second}\r\n❯ \r\n"
        if call_n == 20:
            _grow(q.transcript, _assistant_line())
        if call_n == 21:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path, cap_s=18000.0),  # the 11:20pm reset is ~4 h out
        events={21: _stop_event("3-1-dev-1", "sess", str(q.transcript))},
        script=script,
    )
    assert result.status == "completed"
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"] * 2
    first, fresh = _lifecycle_events(q.adapter, "quota-wait-started")
    assert first["evidence"] == q.wait_evidence()
    pattern = q.adapter.profile.usage_wait_patterns[0]
    assert fresh["evidence"] == f"pane matched {pattern!r}: {second.strip()}"
    assert fresh["resets_at"] == "2026-10-25T23:20:00+00:00"


# ------------------------------------------ usage-limit reset parse (#610)
#
# The matched wait/limit line's `resets …` clause is parsed (`usagereset`) from
# the FULL pane line into `SessionResult.usage_limit_resets`, the heartbeat's
# `quota_resets_at` and `quota-wait-started`'s `resets_at`. A reset the cap could
# not outlast skips the wait. `_quota_adapter` pins the local `now`.


def test_reset_beyond_cap_skips_the_wait(tmp_path, monkeypatch):
    """At 12:00 a `resets 7:20pm` line lies 7h20m out, beyond the 1 h cap: the
    wait the cap would end anyway is never opened. The session ends at the
    admission heartbeat (mono 1090) stalled + parked with the usage evidence and
    the parsed reset, never completed, the timeout untouched, no wait recorded.

    Ablation: drop the reset-beyond-cap branch and the wait opens (quota kinds
    recorded, no `quota-wait-skipped`), running on to its cap."""
    q = _quota_adapter(
        tmp_path, monkeypatch, now=datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    )
    result = _drive_quota(q, _quota_spec(tmp_path, cap_s=3600.0))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == result.usage_limited == q.wait_evidence()
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.result_json is None
    assert result.quota_wait_s == 0.0
    assert q.quota_kinds() == []
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []
    assert _lifecycle_events(q.adapter, "timeout-fired") == []
    (skipped,) = _lifecycle_events(q.adapter, "quota-wait-skipped")
    assert skipped["reason"] == "reset-beyond-cap"
    assert skipped["evidence"] == q.wait_evidence()
    assert skipped["resets_at"] == QUOTA_RESETS
    assert skipped["cap_left_s"] == 3600.0
    assert q.clock["mono"] == 1090.0


def test_reset_within_cap_waits(tmp_path, monkeypatch):
    """At 18:30 the same reset is 50 min out, inside the 1 h cap: the wait opens
    as before, `quota-wait-started` and the heartbeat carry the parsed reset
    while waiting (and only then), and the session completes on its Stop after
    the CLI continues.

    Ablation: compare the reset against the cap with the sign flipped (or
    against zero) and this skips the wait instead."""
    q = _quota_adapter(
        tmp_path, monkeypatch, now=datetime(2026, 10, 25, 18, 30, tzinfo=timezone.utc)
    )

    def script(call_n):
        if call_n == 8:
            _grow(q.transcript, _assistant_line())
        if call_n == 9:
            q.finish_spec()

    result = _drive_quota(
        q,
        _quota_spec(tmp_path, cap_s=3600.0),
        events={9: _stop_event("3-1-dev-1", "sess", str(q.transcript))},
        script=script,
    )
    assert result.status == "completed"
    assert result.usage_limit_resets is None  # it continued: no usage verdict
    assert result.usage_limit_class is None
    assert _lifecycle_events(q.adapter, "quota-wait-skipped") == []
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]
    started = next(e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-started")
    assert started["resets_at"] == QUOTA_RESETS
    (crumb,) = _lifecycle_events(q.adapter, "quota-wait-started")
    assert crumb["resets_at"] == QUOTA_RESETS
    resets = [hb.get("quota_resets_at") for hb in q.heartbeats]
    # heartbeats at mono 1000/1030/1060 (before), 1090…1180 (waiting), 1210
    # (the transcript moved: ended ahead of the write)
    assert resets[:3] == [None] * 3
    assert resets[3:7] == [QUOTA_RESETS] * 4
    assert resets[7:] == [None]


def test_usage_limited_result_carries_the_parsed_reset(tmp_path, monkeypatch):
    """Every usage-limited exit carries the reset parsed from the matched line:
    the stall-expiry gate (quota wait off, silent pane), the timeout-fired look,
    and the quota-wait cap; each also names the wait list it matched (DW-591)."""
    for sub in ("stall", "timeout", "cap"):
        (tmp_path / sub).mkdir()
    stall = _quota_adapter(tmp_path / "stall", monkeypatch, grace=120.0)
    result = _drive_quota(stall, _quota_spec(tmp_path, cap_s=0.0), repaint=False)
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == stall.wait_evidence()
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.usage_limit_class == USAGE_LIMIT_WAIT  # the session-window line

    timeout = _quota_adapter(tmp_path / "timeout", monkeypatch)
    result = _drive_quota(timeout, _quota_spec(tmp_path, cap_s=0.0))
    assert result.status == "timeout"
    assert result.usage_limited == timeout.wait_evidence()
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.usage_limit_class == USAGE_LIMIT_WAIT  # the session-window line

    cap = _quota_adapter(tmp_path / "cap", monkeypatch)
    result = _drive_quota(cap, _quota_spec(tmp_path, cap_s=600.0))
    assert (result.status, result.parked) == ("stalled", True)
    assert _lifecycle_events(cap.adapter, "quota-wait-cap")
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.usage_limit_class == USAGE_LIMIT_WAIT  # the session-window line
    for q in (stall, timeout, cap):
        assert _lifecycle_events(q.adapter, "usage-reset-unparsed") == []


@pytest.mark.parametrize(
    ("clause", "reason"),
    [("7:20pm (Mars/Olympus_Mons)", "zone-unavailable"), ("in a little while", "unparsed")],
)
def test_unparsed_reset_is_crumbed_and_kept_raw(tmp_path, monkeypatch, clause, reason):
    """A reset that does not resolve (a zone this host's database lacks, an
    unknown shape) is a visible degrade: a `usage-reset-unparsed` crumb naming
    why, and the raw clause carried in place of a time. It cannot be compared
    with the cap, so the wait still opens (the cap bounds it) and ends there
    with the raw text on the result. The zone lookup is faked, so no host
    tzdata is read."""
    from bmad_loop import usagereset

    def no_zone(name):
        raise usagereset.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(usagereset, "ZoneInfo", no_zone)
    line = USAGE_SESSION_LINE.replace("7:20pm", clause)
    q = _quota_adapter(tmp_path, monkeypatch, screen=f"{line}\r\n❯ \r\n")
    result = _drive_quota(q, _quota_spec(tmp_path, cap_s=600.0))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limit_resets == clause
    crumbs = _lifecycle_events(q.adapter, "usage-reset-unparsed")
    assert crumbs and all(c["reason"] == reason and c["raw"] == clause for c in crumbs)
    assert _lifecycle_events(q.adapter, "quota-wait-skipped") == []
    started = next(e for e in q.adapter.journal.entries if e["kind"] == "quota-wait-started")
    assert started["resets_at"] == clause
    assert any(hb.get("quota_resets_at") == clause for hb in q.heartbeats)


# ------------------------------- session-start-missing notice
#
# Observation only (with `limits.session_start_exit` off, the default; the
# opt-in exit has its own section below). A session whose profile maps
# SessionStart but that has run `limits.session_start_grace_s` without one gets
# one latched journal entry; a Codex profile's entry names the shared-daemon
# cause. Nothing here ends, nudges or reclassifies the session.


def _start_missing_adapter(tmp_path, monkeypatch, *, hooks_from="claude", grace=None):
    """The plain adapter (the sweep's triage role, `_stall_grace_s` 0) with a fake
    journal and the steerable clock; `hooks_from` swaps in that profile's name
    and hook spec, `grace` overrides the policy's default."""
    adapter, clock, sent = _budget_adapter(tmp_path, monkeypatch)
    assert adapter._stall_grace_s == 0.0
    if hooks_from != "claude":
        donor = get_profile(hooks_from)
        adapter.profile = dataclasses.replace(adapter.profile, name=donor.name, hooks=donor.hooks)
    if grace is not None:
        adapter._session_start_grace_s = grace
    adapter.journal = _FakeJournal()
    return adapter, clock, sent


def _start_missing_script(clock, *, end_at=10):
    """on_call hook: one heartbeat per watcher call from the second on (waited 30,
    60, 90 ...), then past `spec.timeout_s` at `end_at`."""

    def script(call_n):
        if call_n >= 2:
            clock["t"] += generic.HEARTBEAT_INTERVAL_S
        if call_n == end_at:
            clock["t"] += 100_000.0

    return script


def _start_missing_entries(adapter):
    return [e for e in adapter.journal.entries if e["kind"] == "session-start-missing"]


def _run_start_missing(adapter, clock, tmp_path, events=()):
    adapter.watcher = _ScriptedWatcher(list(events), on_call=_start_missing_script(clock))
    return adapter.wait_for_completion(
        _budget_handle(), _budget_spec(tmp_path, mode="off", timeout_s=5000.0)
    )


def test_session_start_missing_fires_once_after_grace(tmp_path, monkeypatch):
    """No SessionStart by the policy's default grace (120 s): one entry at the first
    heartbeat at or past it, latched for every later tick.

    ABLATION: drop the `session_start_noted` latch and every later heartbeat
    appends another entry."""
    adapter, clock, sent = _start_missing_adapter(tmp_path, monkeypatch)
    assert adapter._session_start_grace_s == 120.0  # read from policy
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert sent == []
    assert _start_missing_entries(adapter) == [
        {
            "kind": "session-start-missing",
            "task_id": "b-1",
            "waited_s": 120,
            "grace_s": 120.0,
            "cli": "claude",
        }
    ]


def test_session_start_missing_absent_when_session_start_arrives(tmp_path, monkeypatch):
    """An admitted SessionStart before the grace crossing means no entry.

    ABLATION: drop `saw_session_start = True` and the entry fires at 120 s."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    result = _run_start_missing(adapter, clock, tmp_path, events=[_start_event(transcript)])
    assert result.status == "timeout"
    assert _start_missing_entries(adapter) == []


def test_session_start_missing_disabled_at_zero_grace(tmp_path, monkeypatch):
    """`limits.session_start_grace_s = 0` turns the notice off.

    ABLATION: drop the `grace <= 0` gate and the entry fires on the first
    heartbeat (waited 0 >= grace 0)."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, grace=0.0)
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert _start_missing_entries(adapter) == []


def test_session_start_missing_skipped_for_profile_without_session_start(tmp_path, monkeypatch):
    """A profile whose hooks never map SessionStart (antigravity maps only Stop)
    cannot be missing one. Copilot maps it from a lower-case native name, so the
    gate reads the canonical side of the table.

    ABLATION: drop the SessionStart gate and the antigravity row fires; test the
    native keys instead of the canonical values and the copilot row stays silent."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, hooks_from="antigravity")
    assert "SessionStart" not in adapter.profile.hooks.events.values()
    _run_start_missing(adapter, clock, tmp_path)
    assert _start_missing_entries(adapter) == []

    other = tmp_path / "copilot"
    other.mkdir()
    adapter, clock, _ = _start_missing_adapter(other, monkeypatch, hooks_from="copilot")
    _run_start_missing(adapter, clock, other)
    assert [e["cli"] for e in _start_missing_entries(adapter)] == ["copilot"]


def test_session_start_missing_carries_codex_hint_only_for_codex_dialect(tmp_path, monkeypatch):
    """A `codex-hooks-json` profile's entry names the shared app-server daemon and
    the `--no-daemon` flag; other dialects carry no `hint`.

    ABLATION: drop the dialect gate and the claude entry carries the hint too."""
    from bmad_loop.codex_trust import DAEMON_ENV_HINT, NO_DAEMON_ARG

    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, hooks_from="codex")
    _run_start_missing(adapter, clock, tmp_path)
    (entry,) = _start_missing_entries(adapter)
    assert entry["cli"] == "codex"
    assert entry["hint"] == DAEMON_ENV_HINT
    assert NO_DAEMON_ARG in entry["hint"] and "BMAD_LOOP_*" in entry["hint"]

    other = tmp_path / "claude"
    other.mkdir()
    adapter, clock, _ = _start_missing_adapter(other, monkeypatch)
    _run_start_missing(adapter, clock, other)
    (entry,) = _start_missing_entries(adapter)
    assert "hint" not in entry


def test_session_start_missing_never_ends_or_nudges_the_session(tmp_path, monkeypatch):
    """The notice fires mid-session, and the session still completes on its later
    Stop with the verdict a grace-0 run reaches: no nudge, no stall, no early end.

    ABLATION: return a "stalled" verdict from the notice site and the first run
    ends before its Stop."""

    def run(root, grace):
        root.mkdir()
        adapter, clock, sent = _start_missing_adapter(root, monkeypatch, grace=grace)
        transcript = root / "t.jsonl"
        transcript.write_bytes(b"{}\n")
        (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
        events = [None] * 6 + [_stop_event("b-1", "sess", str(transcript))]
        result = _run_start_missing(adapter, clock, root, events=events)
        return adapter, result, sent

    adapter, result, sent = run(tmp_path / "on", 120.0)
    assert len(_start_missing_entries(adapter)) == 1
    _, control, control_sent = run(tmp_path / "off", 0.0)
    assert result.status == control.status == "completed"
    assert result.result_json == control.result_json == {"ok": True}
    assert result.stop_seen is control.stop_seen is True
    assert sent == control_sent == []


def test_session_start_missing_journal_write_failure_is_swallowed(tmp_path, monkeypatch):
    """An unwritable journal must not end the session: the write is retried on the
    next heartbeat and the session runs to its own end.

    ABLATION: drop the `except OSError` and the session raises out of the loop."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    attempts: list[str] = []

    class _Failing(_FakeJournal):
        def append(self, kind, **fields):
            attempts.append(kind)
            if len(attempts) == 1:
                raise OSError("disk full")
            super().append(kind, **fields)

    adapter.journal = _Failing()
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert attempts == ["session-start-missing", "session-start-missing"]
    assert [e["waited_s"] for e in _start_missing_entries(adapter)] == [150]


# ------------------------------- session-start early exit (opt-in)
#
# `limits.session_start_exit`: a session whose profile maps SessionStart and
# whose wait loop has heard no hook event of any kind by
# `session_start_grace_s` ends there non-completed (via `stall_exit`), so the
# hook-channel-silent stamp routes it to the uncharged pause. Off by default.
# The `_start_missing_*` harness scripts one heartbeat per watcher call (waited
# 0, 30, 60, 90, 120 ...), so the default 120 s grace is crossed at call 5.


def _start_exit_adapter(tmp_path, monkeypatch, **kw):
    adapter, clock, sent = _start_missing_adapter(tmp_path, monkeypatch, **kw)
    adapter._session_start_exit = True
    return adapter, clock, sent


def _run_start_exit(adapter, clock, tmp_path, events=(), handle=None):
    """`_run_start_missing` with the watcher's call count exposed and an optional
    (pinned) handle."""
    watcher = _ScriptedWatcher(list(events), on_call=_start_missing_script(clock))
    adapter.watcher = watcher
    result = adapter.wait_for_completion(
        handle or _budget_handle(), _budget_spec(tmp_path, mode="off", timeout_s=5000.0)
    )
    return result, watcher.calls


def _start_exit_crumbs(adapter):
    return _lifecycle_events(adapter, "session-start-exit", task_id="b-1")


def _later_stop(root):
    """Six silent calls, then a Stop that would complete the session (result.json
    is on disk): an exit at the grace (call 5) must come before it."""
    transcript = root / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    return [None] * 6 + [_stop_event("b-1", "sess", str(transcript))]


def test_session_start_exit_ends_a_silent_session_at_grace(tmp_path, monkeypatch):
    """Switch on, no hook event by the 120 s grace: the notice is journaled, a
    `session-start-exit` crumb written, and the session ends `stalled` +
    `hook_channel_silent` at call 5, ahead of the Stop the script would deliver at
    call 7. No nudge is sent, the result.json on disk is never read, and the
    engine's pause arms route it to the silent-channel pause.

    ABLATION: drop the `_session_start_exit_due` return in the heartbeat block and
    the session completes on the Stop at call 7."""
    from bmad_loop import escalation
    from bmad_loop.model import StoryTask

    adapter, clock, sent = _start_exit_adapter(tmp_path, monkeypatch)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
    result, calls = _run_start_exit(adapter, clock, tmp_path, events=_later_stop(tmp_path))
    assert calls == 5
    assert result.status == "stalled"
    assert result.hook_channel_silent is True
    assert result.parked is False
    assert result.result_json is None
    assert sent == []
    assert [e["waited_s"] for e in _start_missing_entries(adapter)] == [120]
    (crumb,) = _start_exit_crumbs(adapter)
    assert (crumb["waited_s"], crumb["grace_s"]) == (120.0, 120.0)
    assert adapter.mux.captures == ["@1"]  # one look at the pane for a parked prompt
    # The dev arm pauses it, even on a spent attempt budget (uncharged).
    task = StoryTask(story_key="9-0-x", epic=9, attempt=99)
    decision = escalation.decide_dev(task, result, None, Policy())
    assert decision.action == escalation.Action.PAUSE
    assert decision.reason.startswith(escalation.HOOK_CHANNEL_SILENT_PREFIX)


def test_session_start_exit_on_dev_adapter_precedes_the_stall_nudge(tmp_path, monkeypatch):
    """The dev/review adapter arms a stall timer and wake nudges (default
    `dev_stall_grace_s` 600 s, past the 120 s grace): a silent session there ends
    `stalled` + `hook_channel_silent` at the grace, with the crumb and without a
    single nudge typed into the pane.

    ABLATION: drop the `_session_start_exit_due` return in the heartbeat block and
    the session runs on past call 5 until the stall grace expires and a wake nudge
    reaches the mux."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, mux=mux)
    assert adapter._stall_grace_s == 600.0 and adapter._stall_nudges > 0  # read from policy
    adapter._session_start_exit = True
    adapter._window_alive = lambda handle: True
    adapter.journal = _FakeJournal()
    clock = {"t": 1000.0}

    class _Clock:
        monotonic = staticmethod(lambda: clock["t"])
        time = staticmethod(lambda: 0.0)
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(generic, "time", _Clock)
    watcher = _ScriptedWatcher([], on_call=_start_missing_script(clock, end_at=10_000))
    adapter.watcher = watcher
    spec = dataclasses.replace(_dev_spec(tmp_path), timeout_s=5000.0)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert mux.sent == []
    assert watcher.calls == 5
    assert result.status == "stalled"
    assert result.hook_channel_silent is True
    (crumb,) = _lifecycle_events(adapter, "session-start-exit")
    assert (crumb["waited_s"], crumb["grace_s"]) == (120.0, 120.0)


def test_session_start_exit_off_by_default(tmp_path, monkeypatch):
    """Without the switch (the policy default) the same session keeps today's
    behavior: the notice only, and the Stop at call 7 completes it.

    ABLATION: default `LimitsPolicy.session_start_exit` to True and this ends
    stalled at call 5."""
    adapter, clock, sent = _start_missing_adapter(tmp_path, monkeypatch)
    assert adapter._session_start_exit is False  # read from policy
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
    result, _ = _run_start_exit(adapter, clock, tmp_path, events=_later_stop(tmp_path))
    assert result.status == "completed"
    assert sent == []
    assert len(_start_missing_entries(adapter)) == 1
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_off_runs_a_silent_session_to_timeout(tmp_path, monkeypatch):
    """Switch off and no event at all: the session runs to its timeout, as before.

    ABLATION: same as above — the default flipped ends this stalled at call 5."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    result, calls = _run_start_exit(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert calls == 10
    assert _start_exit_crumbs(adapter) == []


@pytest.mark.parametrize("kind", ["foreign", "idless"])
def test_session_start_exit_skipped_once_any_event_is_heard(tmp_path, monkeypatch, kind):
    """Any event the channel delivers proves the relay fires, even one attribution
    drops as foreign (a never-own id under a pinned launch) or admits without a
    session id; neither is a SessionStart, so the notice still fires, but the
    session is not ended early.

    ABLATION: gate the exit on `saw_session_start` instead of
    `_hook_events_heard` and both rows end stalled at call 5."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch)
    handle = None
    if kind == "foreign":
        handle = SessionHandle(
            task_id="b-1", native_id="@1", launched_ns=0, pinned_session_id=str(uuid.uuid4())
        )
        event = _hook_event(
            "SessionEnd", task_id="b-1", session_id="never-own", transcript_path="/x.jsonl"
        )
    else:
        event = _hook_event("Notification", task_id="b-1", session_id=None)
    result, _ = _run_start_exit(adapter, clock, tmp_path, events=[event], handle=handle)
    assert result.status == "timeout"
    assert result.hook_channel_silent is False
    dropped = _lifecycle_events(adapter, "foreign-hook-event-ignored", task_id="b-1")
    assert len(dropped) == (1 if kind == "foreign" else 0)
    assert len(_start_missing_entries(adapter)) == 1
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_skipped_after_session_start(tmp_path, monkeypatch):
    """An admitted SessionStart is a normal session: no exit, no notice.

    ABLATION: drop the `not self._hook_events_heard` clause and this ends stalled
    at call 5."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    result, _ = _run_start_exit(adapter, clock, tmp_path, events=[_start_event(transcript)])
    assert result.status == "timeout"
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_skipped_for_profile_without_session_start(tmp_path, monkeypatch):
    """Antigravity maps only Stop, so silence until the grace is its normal shape,
    not a lost channel.

    ABLATION: drop the SessionStart gate and this ends stalled at call 5."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch, hooks_from="antigravity")
    assert "SessionStart" not in adapter.profile.hooks.events.values()
    result, _ = _run_start_exit(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_skipped_for_hookless_profile(tmp_path, monkeypatch):
    """A hookless profile (hook dialect `none`) has no channel to lose. A valid
    one maps no events at all, so the SessionStart gate already skips it; the
    event table is kept here to pin the `hookless` clause on its own, mirroring
    `_hook_channel_silent`.

    ABLATION: drop the `hookless` gate and this ends stalled at call 5."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch)
    hooks = dataclasses.replace(adapter.profile.hooks, dialect="none")
    adapter.profile = dataclasses.replace(adapter.profile, hooks=hooks)
    assert adapter.profile.hookless
    assert "SessionStart" in adapter.profile.hooks.events.values()
    result, _ = _run_start_exit(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_disabled_at_zero_grace(tmp_path, monkeypatch):
    """Grace 0 turns the exit off along with the notice.

    ABLATION: drop the `grace > 0` clause and this ends stalled on the first
    heartbeat (waited 0 >= grace 0)."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch, grace=0.0)
    result, _ = _run_start_exit(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert _start_missing_entries(adapter) == []
    assert _start_exit_crumbs(adapter) == []


def test_session_start_exit_on_parked_pane_ends_parked(tmp_path, monkeypatch):
    """A startup dialog that matches a parked pattern (the claude footer Claude's
    workspace-trust prompt paints) ends the session parked with that evidence,
    so the parked pause arm takes it ahead of the silent-channel one.

    ABLATION: pass None instead of the pane hit to `stall_exit` and the result is
    not parked."""
    adapter, clock, sent = _start_exit_adapter(tmp_path, monkeypatch)
    adapter.mux = _UnitMux(screen=f"Do you trust the files in this folder?\r\n{BYPASS_FOOTER}\r\n")
    result, calls = _run_start_exit(adapter, clock, tmp_path)
    assert calls == 5
    assert result.status == "stalled"
    assert result.parked is True
    assert result.parked_evidence is not None and BYPASS_FOOTER in result.parked_evidence
    assert result.hook_channel_silent is True
    assert sent == []
    assert len(_start_exit_crumbs(adapter)) == 1


def test_session_start_exit_on_dead_window_is_crashed(tmp_path, monkeypatch):
    """`stall_exit`'s liveness re-probe finding the window gone makes the exit a
    crash, never a stall.

    ABLATION: return the stalled result regardless of the probe in `stall_exit`
    and this reads `stalled`."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch)
    adapter._probe_liveness = lambda handle, site: site != "stall"
    result, calls = _run_start_exit(adapter, clock, tmp_path)
    assert calls == 5
    assert result.status == "crashed"
    assert result.hook_channel_silent is False
    assert len(_start_exit_crumbs(adapter)) == 1


def test_session_start_exit_held_while_quota_wait_is_open(tmp_path, monkeypatch):
    """An open usage-limit quota wait holds the exit: the session ends at the wait's
    cap (500 s) with the usage evidence instead of at the 120 s grace.

    ABLATION: drop the `not quota.waiting` clause and this ends at call 5 with a
    `session-start-exit` crumb and no usage evidence."""
    adapter, clock, _ = _start_exit_adapter(tmp_path, monkeypatch)
    evidence = "pane matched 'x': limit"
    real_quota_wait = generic._QuotaWait

    def open_wait():
        return real_quota_wait(
            waiting=True,
            started_mono=clock["t"],
            started_wall=clock["wall"],
            frozen_remaining=4000.0,
            evidence=evidence,
        )

    monkeypatch.setattr(generic, "_QuotaWait", open_wait)
    watcher = _ScriptedWatcher([], on_call=_start_missing_script(clock, end_at=10_000))
    adapter.watcher = watcher
    spec = dataclasses.replace(
        _budget_spec(tmp_path, mode="off", timeout_s=5000.0), quota_wait_max_s=500.0
    )
    result = adapter.wait_for_completion(_budget_handle(), spec)
    assert result.status == "stalled"
    assert result.parked is True
    assert result.usage_limited == evidence
    assert _start_exit_crumbs(adapter) == []
    assert len(_start_missing_entries(adapter)) == 1


# ------------------------------------------- hook-channel-silent stamp (#752)
#
# Routing signal only. A `timeout`/`stalled` exit on a profile that maps
# SessionStart, with no hook event of any kind heard by the wait loop, is
# stamped `hook_channel_silent`; every other exit keeps the default False.


def test_generic_timeout_with_no_hook_events_stamps_channel_silent(tmp_path, monkeypatch):
    """A session whose relay never fired runs to the timeout and is stamped. The
    stamp never completes it: result.json on disk stays unread."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    (adapter.tasks_dir / "b-1" / "result.json").write_text('{"ok": true}')
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert result.hook_channel_silent is True
    assert result.result_json is None


def test_generic_timeout_after_session_start_is_not_channel_silent(tmp_path, monkeypatch):
    """An admitted SessionStart proves the relay fires, so a later timeout is an
    ordinary (charged) one.

    ABLATION: drop the `not self._hook_events_heard` clause and this stamps."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    result = _run_start_missing(adapter, clock, tmp_path, events=[_start_event(transcript)])
    assert result.status == "timeout"
    assert result.hook_channel_silent is False


def test_channel_silent_evidence_resets_per_attempt(tmp_path, monkeypatch):
    """One adapter drives every attempt of its role, so an event heard by an
    earlier session must not vouch for a later, silent one.

    ABLATION: drop the reset at the top of `_wait_loop` and the second run
    does not stamp."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    first = _run_start_missing(adapter, clock, tmp_path, events=[_start_event(transcript)])
    assert first.hook_channel_silent is False
    second = _run_start_missing(adapter, clock, tmp_path)
    assert second.status == "timeout"
    assert second.hook_channel_silent is True


@pytest.mark.parametrize("kind", ["foreign", "idless"])
def test_foreign_or_idless_event_counts_as_heard(tmp_path, monkeypatch, kind):
    """Any event the channel delivers proves the relay fires, whether attribution
    drops it as foreign (a never-own id's SessionEnd under a pinned launch,
    DW-508) or admits it without a session id.

    ABLATION: set `_hook_events_heard` after `attribution.admit` admits the event
    instead of before, and the foreign row stamps; drop the set and both stamp."""

    def events(pinned):
        if kind == "foreign":
            return [_hook_event("SessionEnd", session_id="never-own", transcript_path="/x.jsonl")]
        return [_hook_event("Notification", session_id=None)]

    adapter, result, _ = _pinned_timeout_run(tmp_path, monkeypatch, events)
    dropped = _lifecycle_events(adapter, "foreign-hook-event-ignored")
    assert len(dropped) == (1 if kind == "foreign" else 0)
    assert result.hook_channel_silent is False


def test_stop_only_profile_never_stamps_channel_silent(tmp_path, monkeypatch):
    """Antigravity maps only Stop, so silence until the timeout is its normal
    shape, not a lost channel.

    ABLATION: drop the SessionStart gate and this stamps."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, hooks_from="antigravity")
    assert "SessionStart" not in adapter.profile.hooks.events.values()
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert result.hook_channel_silent is False


def test_hookless_profile_never_stamps_channel_silent(tmp_path, monkeypatch):
    """A hookless profile observes completion itself; its hook channel is never
    expected to speak. The events map keeps SessionStart here so the SessionStart
    gate cannot mask the hookless one.

    ABLATION: drop the `not self.profile.hookless` clause and this stamps."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    adapter.profile = dataclasses.replace(
        adapter.profile, hooks=dataclasses.replace(adapter.profile.hooks, dialect="none")
    )
    assert adapter.profile.hookless
    assert "SessionStart" in adapter.profile.hooks.events.values()
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "timeout"
    assert result.hook_channel_silent is False


def test_crashed_session_is_not_channel_silent(tmp_path, monkeypatch):
    """A window that died is a crash, whatever the channel did: only a
    timeout/stall is the lost-channel signature.

    ABLATION: add "crashed" to the status gate and this stamps."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    adapter._window_alive = lambda handle: False
    result = _run_start_missing(adapter, clock, tmp_path)
    assert result.status == "crashed"
    assert result.hook_channel_silent is False


# ------------------------------------------------ session-model notice (#859)
#
# Observation only. The first admitted SessionStart whose hook carries a `model`
# gets one `session-model` row (the CLI's launch model); later SessionStarts —
# a /clear or compact rebind, or a Codex subagent reusing the parent's id — never
# re-journal it.


def _session_model_entries(adapter):
    return [e for e in adapter.journal.entries if e["kind"] == "session-model"]


def _model_start(transcript, model, **kw):
    return _hook_event(
        "SessionStart", task_id="b-1", transcript_path=str(transcript), model=model, **kw
    )


def test_session_model_journaled_once_from_first_session_start(tmp_path, monkeypatch):
    """A SessionStart carrying `model` journals one `session-model` row naming it,
    the task and the CLI profile; a later rebind SessionStart does not add another.

    ABLATION: drop the `session_model_noted` latch and the rebind appends a second
    row."""
    adapter, clock, sent = _start_missing_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    events = [
        _model_start(transcript, "claude-opus-4-6[1m]"),
        _model_start(transcript, "claude-opus-4-6[1m]", source="clear", session_id="sess2"),
    ]
    result = _run_start_missing(adapter, clock, tmp_path, events=events)
    assert result.status == "timeout"
    assert sent == []
    assert _session_model_entries(adapter) == [
        {
            "kind": "session-model",
            "task_id": "b-1",
            "model": "claude-opus-4-6[1m]",
            "cli": "claude",
        }
    ]


def test_session_model_not_journaled_without_hook_model(tmp_path, monkeypatch):
    """A SessionStart without a hook `model` (Claude may omit it; Gemini, Copilot
    and agy never send one) journals nothing — and does not latch, so a later one
    that carries it still journals.

    ABLATION: drop the `event.model` test and the first SessionStart journals a
    row with `model=None`."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    result = _run_start_missing(adapter, clock, tmp_path, events=[_model_start(transcript, None)])
    assert result.status == "timeout"
    assert _session_model_entries(adapter) == []

    second = tmp_path / "second"
    second.mkdir()
    adapter, clock, _ = _start_missing_adapter(second, monkeypatch)
    events = [_model_start(transcript, None), _model_start(transcript, "claude-sonnet-4-6")]
    _run_start_missing(adapter, clock, second, events=events)
    assert [e["model"] for e in _session_model_entries(adapter)] == ["claude-sonnet-4-6"]


def test_later_same_sid_session_start_does_not_rejournal_model(tmp_path, monkeypatch):
    """Codex subagent hooks reuse the parent's session id, so a later same-sid
    SessionStart is admitted and may carry the child's model: only the first
    (launch) model is journaled.

    ABLATION: drop the `session_model_noted` latch and the child's model lands
    as a second row."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, hooks_from="codex")
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    events = [_model_start(transcript, "gpt-5.5-codex"), _model_start(transcript, "gpt-5.5-mini")]
    result = _run_start_missing(adapter, clock, tmp_path, events=events)
    assert result.status == "timeout"
    assert _session_model_entries(adapter) == [
        {"kind": "session-model", "task_id": "b-1", "model": "gpt-5.5-codex", "cli": "codex"}
    ]


def test_codex_model_less_first_start_latches_against_child_model(tmp_path, monkeypatch):
    """On Codex the first admitted SessionStart latches even with no `model`: a
    later same-sid start may be a subagent's, and its model must not label the
    launch. (Claude stays open — see the test above.)

    ABLATION: drop the codex-dialect arm of the latch and the child's model is
    journaled as the session's."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch, hooks_from="codex")
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    events = [_model_start(transcript, None), _model_start(transcript, "gpt-5.5-mini")]
    result = _run_start_missing(adapter, clock, tmp_path, events=events)
    assert result.status == "timeout"
    assert _session_model_entries(adapter) == []


def test_session_model_journal_failure_is_crumbed(tmp_path, monkeypatch):
    """An unwritable journal loses the `session-model` row but leaves a
    `session-model-unjournaled` lifecycle crumb naming the model and the fault,
    and the session runs to its own end.

    ABLATION: drop the crumb in the `except OSError` and no line is written."""
    adapter, clock, _ = _start_missing_adapter(tmp_path, monkeypatch)

    class _Failing(_FakeJournal):
        def append(self, kind, **fields):
            if kind == "session-model":
                raise OSError("disk full")
            super().append(kind, **fields)

    adapter.journal = _Failing()
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"{}\n")
    events = [_model_start(transcript, "claude-opus-5-5")]
    result = _run_start_missing(adapter, clock, tmp_path, events=events)
    assert result.status == "timeout"
    (crumb,) = _lifecycle_events(adapter, "session-model-unjournaled", task_id="b-1")
    assert (crumb["model"], crumb["error"]) == ("claude-opus-5-5", "OSError: disk full")


# agy fires no SessionStart and names its model only on Stop (`modelName`,
# DW-634): the first fully-idle top-level Stop carrying one journals the row.


def _agy_model_stop(fully_idle, model, session_id="agy-parent", transcript="/final.jsonl"):
    return HookEvent(
        ts=1,
        event="Stop",
        task_id="3-1-dev-1",
        session_id=session_id,
        transcript_path=transcript,
        path=Path("x"),
        fully_idle=fully_idle,
        model=model,
    )


def _model_stop_adapter(tmp_path, profile_name="antigravity"):
    adapter, impl = make_dev_adapter(tmp_path, profile_name=profile_name)
    adapter.journal = _FakeJournal()
    (impl / "spec-3-1-foo.md").write_text(
        "---\nstatus: done\n---\n\n## Auto Run Result\n\nStatus: done\n"
    )
    return adapter


def test_agy_fully_idle_stop_journals_the_session_model(tmp_path):
    """The yield Stop's model is never the row's; the final fully-idle Stop's is.

    ABLATION: drop the note in the Stop branch and no row is written; drop its
    `fully_idle is True` test and move it above the `fully_idle is False` branch,
    and the yield's model lands."""
    parent_t, _ = _agy_brain(tmp_path)
    adapter = _model_stop_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _agy_model_stop(False, "gemini-yield", transcript=parent_t),
            _agy_model_stop(True, "gemini-4-argon-medium", transcript=parent_t),
        ]
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert _session_model_entries(adapter) == [
        {
            "kind": "session-model",
            "task_id": "3-1-dev-1",
            "model": "gemini-4-argon-medium",
            "cli": "antigravity",
        }
    ]


def test_agy_child_stop_model_is_not_the_session_model(tmp_path):
    """A subagent's fully-idle Stop (spawn marker in a sibling folder) is dropped
    before the note, so only the parent's own final Stop names the model.

    ABLATION: move the note above the spawn-marker filter and the child's model
    lands as the row."""
    parent_t, child_t = _agy_brain(tmp_path)
    adapter = _model_stop_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher(
        [
            _agy_model_stop(True, "gemini-child", session_id="agy-child", transcript=child_t),
            _agy_model_stop(True, "gemini-parent", transcript=parent_t),
        ]
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert result.session_id == "agy-parent"
    assert [e["model"] for e in _session_model_entries(adapter)] == ["gemini-parent"]


@pytest.mark.parametrize("fault", ["unjudged", "unreadable"])
def test_agy_stop_admitted_unjudged_does_not_name_the_session_model(tmp_path, monkeypatch, fault):
    """A Stop the spawn-marker filter admits without judging it own still
    completes the session (fail open), but its model is not journaled: it may be
    a child's.

    ABLATION: drop `not stop_owner_unjudged` from the Stop note and both cases
    journal the Stop's model."""
    parent_t, _ = _agy_brain(tmp_path)
    if fault == "unjudged":
        transcript = "/final.jsonl"  # no ancestor named by the id: nowhere to look
    else:
        transcript = parent_t

        def unreadable(*_args, **_kwargs):
            raise PermissionError("brain listing denied")

        monkeypatch.setattr(generic, "_spawn_marker_verdict", unreadable)
    adapter = _model_stop_adapter(tmp_path)
    adapter.watcher = _ScriptedWatcher([_agy_model_stop(True, "gemini-x", transcript=transcript)])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert _session_model_entries(adapter) == []
    crumb = "subagent-marker-unjudged" if fault == "unjudged" else "subagent-marker-unreadable"
    assert len(_lifecycle_events(adapter, crumb)) == 1  # the skip is visible


def test_stop_model_without_fully_idle_is_not_journaled(tmp_path):
    """Only agy sends `fully_idle`: another CLI's Stop carrying a model (a Codex
    subagent's reuses the parent id) never labels the session.

    ABLATION: drop the `fully_idle is True` test and the Stop journals a row."""
    adapter = _model_stop_adapter(tmp_path, profile_name="claude")
    adapter.watcher = _ScriptedWatcher([_agy_model_stop(None, "gpt-5.5-mini")])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert _session_model_entries(adapter) == []


def test_session_start_model_wins_over_a_stop_model(tmp_path):
    """A SessionStart that noted the model latches: a later fully-idle Stop
    carrying one adds no second row.

    ABLATION: drop the `not session_model_noted` test from the Stop note and the
    Stop's model lands as a second row."""
    adapter = _model_stop_adapter(tmp_path)
    start = dataclasses.replace(_session_start("3-1-dev-1", None), session_id="agy-parent")
    adapter.watcher = _ScriptedWatcher(
        [
            dataclasses.replace(start, model="gemini-start"),
            _agy_model_stop(True, "gemini-stop"),
        ]
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "completed"
    assert [e["model"] for e in _session_model_entries(adapter)] == ["gemini-start"]


# --------------------------------------------- Claude Code StopFailure (#865)
#
# Claude Code fires `StopFailure` INSTEAD of `Stop` when an API error ends a
# turn. claude's `[hooks.stop_failure_types]` maps the hook's `error` to an
# action the wait loop takes at the event: a transient error gets the stop
# nudge, an account error ends the session parked, and `rate_limit` is split by
# its message against the usage-limit lists. It never completes a session.


def _stop_failure_event(error, message=None, *, details=None, transcript_path=None):
    return dataclasses.replace(
        _hook_event("StopFailure", transcript_path=transcript_path),
        stop_error=error,
        stop_error_details=details,
        stop_message=message,
    )


def _stop_nudges(mux):
    return [text for _, text in mux.sent if text == generic.NUDGE_TEXT]


@pytest.mark.parametrize("error", ["server_error", "overloaded", "unknown"])
def test_transient_stop_failure_types_the_stop_nudge(tmp_path, monkeypatch, error):
    """A transient API error ends the turn with no Stop: the result-less Stop's
    nudge goes out at the event, from the same budget. It completes nothing and
    latches no `stop_seen`; unanswered, the grace expiry stalls the session as
    before and the error rides out on the result."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event(error, "Connection lost")], nudges=0
    )
    adapter._stop_nudges = 1
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert mux.sent == [("@1", generic.NUDGE_TEXT)]
    assert result.status == "stalled"
    assert result.stop_seen is False
    assert result.parked is False
    assert result.stop_failure == error
    (crumb,) = _lifecycle_events(adapter, "stop-failure")
    assert (crumb["error"], crumb["action"], crumb["message"]) == (
        error,
        "transient",
        "Connection lost",
    )


def test_transient_stop_failure_nudge_send_failure_is_crumbed(tmp_path, monkeypatch):
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("server_error")], nudges=0
    )
    adapter._stop_nudges = 1

    def fail_send(window_id, text):
        raise MultiplexerError("window gone")

    mux.send_text = fail_send
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    (failed,) = _lifecycle_events(adapter, "nudge-send-failed")
    assert failed["nudge"] == "stop-failure"


def test_transient_stop_failure_withholds_the_nudge_during_a_quota_wait(tmp_path, monkeypatch):
    """A quota wait is open (the CLI waits out a usage-window reset): typing the
    nudge into it can only reproduce the limit line, so it is withheld, crumbed
    like the result-less Stop's, and the wait runs on to its cap."""
    q = _quota_adapter(tmp_path, monkeypatch)
    q.adapter._stop_nudges = 1
    result = _drive_quota(
        q,
        _quota_spec(tmp_path, timeout_s=120.0, cap_s=200.0),
        events={7: _stop_failure_event("overloaded")},
    )
    assert q.mux.sent == []
    (withheld,) = _lifecycle_events(q.adapter, "stop-nudge-withheld")
    assert withheld["reason"] == "quota-wait"
    assert withheld["hook_event"] == "StopFailure"
    assert withheld["nudge_due"] is True
    assert (result.status, result.parked) == ("stalled", True)
    assert result.stop_failure == "overloaded"


def test_transient_stop_failure_in_a_dev_session_types_the_wake_nudge(tmp_path, monkeypatch):
    """The dev adapter's real knobs: no result-file nudge (the skill writes no
    result.json), a wake-nudge budget. The transient error gets the wake nudge at
    the event, from the stall budget, instead of after the grace runs out in
    silence; unanswered, the next expiry spends the rest and the session stalls.

    ABLATION: drop the `stall_nudge_due` branch and the first `send_text` comes
    one grace later, after a `stop-failure-nudge-exhausted` crumb."""
    sends: list[int] = []
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_stop_failure_event("overloaded")])
    assert adapter._stop_nudges == 0
    send = mux.send_text

    def counting_send(window_id, text):
        sends.append(len(_lifecycle_events(adapter, "stop-failure")))
        return send(window_id, text)

    mux.send_text = counting_send
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert _stop_nudges(mux) == []
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    # the first wake nudge went out on the StopFailure tick, not a grace later
    assert sends[0] == 1
    assert _lifecycle_events(adapter, "stop-failure-nudge-exhausted") == []
    assert (result.status, result.parked, result.stop_failure) == ("stalled", False, "overloaded")


def test_transient_stop_failure_wake_nudge_honors_the_cap(tmp_path, monkeypatch):
    """The wake nudge at the event is bounded by the session's attempt cap like one
    at grace expiry: a grace expiry spends the cap of 1 first, so the later
    StopFailure types nothing.

    ABLATION: drop the cap clause from `stall_nudge_due` and a second wake nudge
    goes out at the event."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [None, _stop_failure_event("server_error")]
    )
    spec = dataclasses.replace(_dev_spec(tmp_path), stall_nudges_cap=1)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT]
    assert result.status == "stalled"


def test_transient_stop_failure_never_types_into_a_parked_cli(tmp_path, monkeypatch):
    """A parked latch (a CLI waiting on a human) withholds the wake nudge at the
    event too, and the stall expiry ends the session parked (#727)."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt"), _stop_failure_event("server_error")],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert _stall_nudges(mux) == []
    (withheld,) = _lifecycle_events(adapter, "stop-nudge-withheld")
    assert (withheld["reason"], withheld["hook_event"]) == ("parked", "StopFailure")
    assert (result.status, result.parked) == ("stalled", True)


def test_transient_stop_failure_never_types_the_stop_nudge_into_a_parked_cli(tmp_path, monkeypatch):
    """A result-file session with stop-nudge budget left: a StopFailure after a
    permission prompt does not prove the prompt was answered, so the result-file
    nudge (and its Enter) is withheld like the wake nudge, and the stall expiry
    ends the session parked (#727).

    ABLATION: check the parked latch only before the wake nudge and NUDGE_TEXT is
    typed into the permission dialog."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_hook_event("Notification", "permission_prompt"), _stop_failure_event("overloaded")],
        nudges=0,
    )
    adapter._stop_nudges = 1
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert mux.sent == []
    (withheld,) = _lifecycle_events(adapter, "stop-nudge-withheld")
    assert (withheld["reason"], withheld["hook_event"]) == ("parked", "StopFailure")
    assert (result.status, result.parked) == ("stalled", True)


def test_transient_stop_failure_after_the_nudges_run_out_falls_to_the_stall(tmp_path, monkeypatch):
    """No stop nudge and no wake nudge left: crumbed, and the session keeps today's
    stall path, a charged `stalled` (#764: an unrecovered transient error is not a
    pause)."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("server_error")], nudges=0
    )
    adapter._stop_nudges = 0
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert _stop_nudges(mux) == []
    assert _stall_nudges(mux) == []
    assert (result.status, result.parked, result.usage_limited) == ("stalled", False, None)
    (exhausted,) = _lifecycle_events(adapter, "stop-failure-nudge-exhausted")
    assert exhausted["error"] == "server_error"
    from bmad_loop.escalation import Action, decide_dev
    from bmad_loop.model import StoryTask

    decision = decide_dev(
        StoryTask(story_key="3-1", epic=3, attempt=1), result, None, Policy(limits=LimitsPolicy())
    )
    assert decision.action == Action.RETRY


def test_account_stop_failure_exits_parked(tmp_path, monkeypatch):
    """An account error only an operator can fix ends the session at once,
    `stalled` + `parked` with the error as evidence, and nothing typed into it.
    The engine's dev decider pauses it uncharged, naming the error."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("billing_error", "Credit balance is too low")],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("stalled", True)
    assert result.parked_evidence == "StopFailure(billing_error): Credit balance is too low"
    assert result.usage_limited is None
    assert result.stop_failure == "billing_error"
    assert result.stop_seen is False
    assert mux.sent == []
    from bmad_loop.escalation import Action, decide_dev
    from bmad_loop.model import StoryTask

    decision = decide_dev(
        StoryTask(story_key="3-1", epic=3, attempt=1), result, None, Policy(limits=LimitsPolicy())
    )
    assert decision.action == Action.PAUSE
    assert decision.reason.startswith("parked: dev session stalled (StopFailure(billing_error)")


@pytest.mark.parametrize(
    ("message", "details", "said"),
    [(None, "402 Payment Required", "402 Payment Required"), (None, None, "no message")],
)
def test_account_stop_failure_evidence_falls_back_to_details(
    tmp_path, monkeypatch, message, details, said
):
    adapter, _ = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("authentication_failed", message, details=details)],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.parked_evidence == f"StopFailure(authentication_failed): {said}"


def test_rate_limit_stop_failure_matching_a_blocked_pattern_is_usage_limited(tmp_path, monkeypatch):
    """A `rate_limit` whose message is the credit-exhaustion line: the CLI will
    not continue by itself, so the session ends usage-limited (BLOCKED) at once,
    the evidence naming the hook message rather than a pane look."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("rate_limit", USAGE_CREDITS_LINE)]
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    pattern = adapter.profile.usage_limit_patterns[0]
    evidence = f"StopFailure(rate_limit) message matched {pattern!r}: {USAGE_CREDITS_LINE.strip()}"
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == evidence
    assert result.parked_evidence == evidence
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED
    assert result.usage_limit_resets is None
    assert result.stop_failure == "rate_limit"
    assert mux.sent == []


def test_rate_limit_stop_failure_matching_a_wait_pattern_admits_the_quota_wait_without_a_pane_hit(
    tmp_path, monkeypatch
):
    """A `rate_limit` whose message is the session-limit line, on a pane that
    shows nothing (herdr cannot capture one): the quota wait admits on the hook's
    line at the usual idle gate, parses its reset, and runs to its cap.

    Ablation: drop the admission's StopFailure fallback and no wait opens; the
    session times out instead."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    result = _drive_quota(
        q,
        _quota_spec(tmp_path, timeout_s=120.0, cap_s=200.0),
        events={2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE)},
    )
    pattern = q.adapter.profile.usage_wait_patterns[0]
    evidence = f"StopFailure(rate_limit) message matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"
    (pending,) = _lifecycle_events(q.adapter, "stop-failure-quota-wait-pending")
    assert pending["evidence"] == evidence
    (started,) = _lifecycle_events(q.adapter, "quota-wait-started")
    assert started["evidence"] == evidence
    assert _lifecycle_events(q.adapter, "timeout-fired") == []
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == evidence
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.stop_failure == "rate_limit"
    # The heartbeat carries the latched error only once it is latched.
    assert "stop_failure" not in q.heartbeats[0]
    assert q.heartbeats[-1]["stop_failure"] == "rate_limit"


def test_unmatched_rate_limit_stop_failure_keeps_the_stall_timing(tmp_path, monkeypatch):
    """A `rate_limit` whose message matches neither usage list (an ordinary 429):
    crumbed, and the grace expiry decides as it does today."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("rate_limit", "API Error: 429 Too Many Requests")],
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    (crumb,) = _lifecycle_events(adapter, "stop-failure-rate-limit-unmatched")
    assert crumb["error"] == "rate_limit"
    assert _stop_nudges(mux) == []
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    assert (result.status, result.parked, result.usage_limited) == ("stalled", False, None)
    assert result.stop_failure == "rate_limit"


def _decide_dev(result, attempt=1):
    from bmad_loop.escalation import decide_dev
    from bmad_loop.model import StoryTask

    return decide_dev(
        StoryTask(story_key="3-1", epic=3, attempt=attempt),
        result,
        None,
        Policy(limits=LimitsPolicy()),
    )


def _dies_at(q, call):
    """Kill `q`'s window from wait call `call` on (a `_drive_quota` script)."""
    alive = {"v": True}
    q.adapter._window_alive = lambda handle: alive["v"]

    def script(call_n):
        if call_n >= call:
            alive["v"] = False

    return script


def test_account_stop_failure_then_window_death_is_parked_not_charged(tmp_path, monkeypatch):
    """#959: the user's own StopFailure hook kills the window, so the stall
    re-probe finds it dead. The latched account error still labels the crash
    parked, with the live exit's evidence, and the dev decider pauses it
    uncharged instead of retrying.

    Ablation: drop the account arm of `_relabel_dead_window` and this fails on
    `parked is False` (and a RETRY)."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("billing_error", "Credit balance is too low")],
        alive=lambda handle: False,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert (result.status, result.parked) == ("crashed", True)
    assert result.parked_evidence == "StopFailure(billing_error): Credit balance is too low"
    assert result.usage_limited is None
    assert result.stop_failure == "billing_error"
    assert result.stop_failure_action == "account"
    assert result.stop_seen is False
    assert mux.sent == []
    (crumb,) = _lifecycle_events(adapter, "crash-relabeled")
    assert (crumb["kind"], crumb["error"]) == ("account", "billing_error")
    from bmad_loop.escalation import Action

    decision = _decide_dev(result)
    assert decision.action == Action.PAUSE
    assert decision.reason.startswith("parked: dev session crashed (StopFailure(billing_error)")


def test_blocked_rate_limit_stop_failure_then_window_death_is_usage_limited(tmp_path, monkeypatch):
    """#959: a blocked usage StopFailure, then a dead window at the stall
    re-probe: the crash carries the usage-limit labels, so the env-fault
    classifier's usage shortcut stamps it and the decider pauses uncharged.

    Ablation: drop the blocked/wait arm of `_relabel_dead_window` and this fails
    on `usage_limited is None` (and a RETRY)."""
    adapter, _ = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("rate_limit", USAGE_CREDITS_LINE)],
        alive=lambda handle: False,
    )
    spec = _dev_spec(tmp_path)
    result = adapter.wait_for_completion(_dev_handle(), spec)
    pattern = adapter.profile.usage_limit_patterns[0]
    evidence = f"StopFailure(rate_limit) message matched {pattern!r}: {USAGE_CREDITS_LINE.strip()}"
    assert (result.status, result.parked) == ("crashed", False)
    assert result.usage_limited == evidence
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED
    assert result.usage_limit_resets is None
    assert result.stop_failure_action == "rate_limit"
    result = adapter._classify_env_fault(_dev_handle(), spec, result)
    assert result.env_fault is True
    from bmad_loop.escalation import Action

    decision = _decide_dev(result)
    assert decision.action == Action.PAUSE
    assert decision.usage_limit is not None
    assert decision.usage_limit.limit_class == USAGE_LIMIT_BLOCKED


def test_wait_rate_limit_stop_failure_then_window_death_is_usage_limited(tmp_path, monkeypatch):
    """#959: a wait-class usage StopFailure latches its reset; the window dies
    before any quota wait admits. The crash is usage-limited WAIT with the
    reset carried.

    Ablation: drop the blocked/wait arm of `_relabel_dead_window` and this fails
    on `usage_limited is None`."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE)},
        script=_dies_at(q, 3),
    )
    pattern = q.adapter.profile.usage_wait_patterns[0]
    evidence = f"StopFailure(rate_limit) message matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []
    assert (result.status, result.parked) == ("crashed", False)
    assert result.usage_limited == evidence
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    (crumb,) = _lifecycle_events(q.adapter, "crash-relabeled")
    assert (crumb["kind"], crumb["error"]) == ("wait", "rate_limit")
    result = q.adapter._classify_env_fault(_dev_handle(), _quota_spec(tmp_path), result)
    from bmad_loop.escalation import Action

    decision = _decide_dev(result)
    assert decision.action == Action.PAUSE
    assert decision.usage_limit is not None


def test_pane_quota_wait_then_window_death_is_usage_limited(tmp_path, monkeypatch):
    """#959: no StopFailure (a pre-2.1.78 claude, or another CLI); the pane's
    wait line opened a quota wait and the window died inside it. The crash
    carries the wait's evidence and reset as a WAIT usage limit.

    Ablation: drop the quota-wait arm of `_relabel_dead_window` and this fails
    on `usage_limited is None`."""
    q = _quota_adapter(tmp_path, monkeypatch)
    result = _drive_quota(q, _quota_spec(tmp_path), script=_dies_at(q, 8))
    assert len(_lifecycle_events(q.adapter, "quota-wait-started")) == 1
    assert result.status == "crashed"
    assert result.usage_limited == q.wait_evidence()
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.stop_failure is None
    assert result.stop_failure_action is None
    (crumb,) = _lifecycle_events(q.adapter, "crash-relabeled")
    assert (crumb["kind"], crumb["error"]) == ("quota-wait", None)
    # The open wait is still closed for the journal on the way out.
    assert q.quota_kinds() == ["quota-wait-started", "quota-wait-ended"]


def test_unmatched_rate_limit_then_window_death_stays_charged(tmp_path, monkeypatch):
    """An ordinary 429 (`rate_limit` matching neither usage list) leaves no
    classification: the dead window is a plain crash, charged as today."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={2: _stop_failure_event("rate_limit", "API Error: 429 Too Many Requests")},
        script=_dies_at(q, 3),
    )
    assert result.status == "crashed"
    assert (result.usage_limited, result.parked) == (None, False)
    assert result.stop_failure == "rate_limit"
    assert result.stop_failure_action == "rate_limit"
    assert _lifecycle_events(q.adapter, "crash-relabeled") == []
    from bmad_loop.escalation import Action

    assert _decide_dev(result).action == Action.RETRY


def test_a_stop_clears_the_stop_failure_kind(tmp_path, monkeypatch):
    """A Stop after a wait-class StopFailure proves the turn recovered: the
    window dying afterwards is a plain crash. (An account StopFailure exits at
    once, so no Stop can follow it.)"""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={
            2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE),
            3: _stop_event("3-1-dev-1", "sess", str(q.transcript)),
        },
        script=_dies_at(q, 4),
    )
    assert result.status == "crashed"
    assert (result.usage_limited, result.parked) == (None, False)
    assert (result.stop_failure, result.stop_failure_action) == (None, None)
    assert _lifecycle_events(q.adapter, "crash-relabeled") == []


def test_transcript_activity_clears_a_wait_kind(tmp_path, monkeypatch):
    """A transcript write after a wait-class StopFailure is a CLI that went on
    by itself: the classification clears (crumbed), and a later window death is
    a plain crash. The error itself stays latched.

    Ablation: drop the `stop-failure-kind-cleared` clear and this fails on a
    usage-limited result."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    dies = _dies_at(q, 5)

    def script(call_n):
        if call_n == 3:
            _grow(q.transcript, _assistant_line())
        dies(call_n)

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE)},
        script=script,
    )
    (cleared,) = _lifecycle_events(q.adapter, "stop-failure-kind-cleared")
    assert (cleared["error"], cleared["stop_failure_kind"]) == ("rate_limit", "wait")
    assert result.status == "crashed"
    assert (result.usage_limited, result.parked) == (None, False)
    assert result.stop_failure == "rate_limit"
    assert _lifecycle_events(q.adapter, "crash-relabeled") == []


def test_crash_with_a_result_json_is_not_relabeled(tmp_path, monkeypatch):
    """The crash-path read-back still wins: a window that dies after a latched
    wait-class StopFailure but with the terminal spec on disk completes, with
    no usage-limit or parked label."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    dies = _dies_at(q, 3)

    def script(call_n):
        if call_n == 3:
            _grow(q.log, b"worked on the story\n" * 200)  # the #261 proof of work
            q.finish_spec()
        dies(call_n)

    result = _drive_quota(
        q,
        _quota_spec(tmp_path),
        events={2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE)},
        script=script,
    )
    assert result.status == "completed"
    assert result.result_json is not None
    assert (result.usage_limited, result.parked, result.usage_limit_class) == (None, False, None)
    assert _lifecycle_events(q.adapter, "crash-relabeled") == []


@pytest.mark.parametrize("alive", [True, False])
def test_stop_failure_action_is_stamped_on_every_exit(tmp_path, monkeypatch, alive):
    """The mapped action rides out with the error on the live (stalled) exit
    and the dead-window (crashed) one alike."""
    adapter, _ = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("authentication_failed", "Invalid API key")],
        alive=lambda handle: alive,
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == ("stalled" if alive else "crashed")
    assert result.parked is True
    assert (result.stop_failure, result.stop_failure_action) == ("authentication_failed", "account")


# --- usage-relaunch mode (#959): the adapter ends a usage-limited session at
# once so the engine can relaunch it uncharged ---

HTTP_429 = "API Error: 429 Too Many Requests"


def _relaunch_spec(spec: SessionSpec, *, left: bool = True) -> SessionSpec:
    return dataclasses.replace(spec, usage_relaunch_mode=True, usage_relaunch_left=left)


def _decide_dev_relaunch(result, *, usage_relaunches=0):
    from bmad_loop.escalation import decide_dev
    from bmad_loop.model import StoryTask

    task = StoryTask(story_key="3-1", epic=3, attempt=1 + usage_relaunches)
    task.dev_usage_relaunches = usage_relaunches
    return decide_dev(
        task, result, None, Policy(limits=LimitsPolicy(usage_limit_action="relaunch"))
    )


@pytest.mark.parametrize("alive", [True, False])
@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("model_not_found", "model claude-nope does not exist"),
        ("cloud_credential_error", "could not load cloud credentials"),
    ],
)
def test_account_fatal_stop_failure_exits_parked_and_never_relaunches(
    tmp_path, monkeypatch, alive, error, message
):
    """DW-613: claude maps `model_not_found` and `cloud_credential_error` to
    `account-fatal`. In relaunch mode with budget left the adapter ends the
    session parked at the event exactly as for `account` (live `stalled`, or a
    dead window relabeled `crashed` + parked), the result carries the mapped
    `account-fatal`, nothing is typed, and the relaunch-mode decider pauses it
    instead of relaunching.

    Ablation: leave the wait loop's parked arm at `action == "account"` and the
    live exit is never taken (the error is ignored, `parked is False`)."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event(error, message)],
        alive=lambda handle: alive,
    )
    result = adapter.wait_for_completion(_dev_handle(), _relaunch_spec(_dev_spec(tmp_path)))
    assert (result.status, result.parked) == ("stalled" if alive else "crashed", True)
    assert result.parked_evidence == f"StopFailure({error}): {message}"
    assert result.usage_limited is None
    assert (result.stop_failure, result.stop_failure_action) == (error, "account-fatal")
    assert result.stop_seen is False
    assert mux.sent == []
    relabeled = _lifecycle_events(adapter, "crash-relabeled")
    if alive:
        assert relabeled == []
    else:
        (crumb,) = relabeled
        assert (crumb["kind"], crumb["error"]) == ("account", error)
    from bmad_loop.escalation import Action

    decision = _decide_dev_relaunch(result)
    assert decision.action == Action.PAUSE
    assert decision.uncharged is False
    assert decision.reason.startswith("parked: dev session ")


def test_relaunch_mode_wait_stop_failure_exits_at_once(tmp_path, monkeypatch):
    """Relaunch budget left: a wait-class usage StopFailure ends the session at
    the event, stalled + usage-limited WAIT with the reset carried, instead of
    waiting for the quota wait to admit. The decider relaunches it uncharged.

    Ablation: drop the WAIT arm's `usage_relaunch_left` exit and the quota wait
    admits on the hook's line instead (`quota-wait-started`)."""
    q = _quota_adapter(tmp_path, monkeypatch, screen="")
    result = _drive_quota(
        q,
        _relaunch_spec(_quota_spec(tmp_path, timeout_s=120.0, cap_s=200.0)),
        events={2: _stop_failure_event("rate_limit", USAGE_SESSION_LINE)},
    )
    pattern = q.adapter.profile.usage_wait_patterns[0]
    evidence = f"StopFailure(rate_limit) message matched {pattern!r}: {USAGE_SESSION_LINE.strip()}"
    assert q.adapter.watcher.calls == 2  # the StopFailure's own tick
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []
    (skipped,) = _lifecycle_events(q.adapter, "quota-wait-skipped")
    assert (skipped["reason"], skipped["evidence"]) == ("usage-relaunch", evidence)
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == evidence
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    assert result.stop_seen is False
    from bmad_loop.escalation import Action

    decision = _decide_dev_relaunch(result)
    assert (decision.action, decision.uncharged) == (Action.RETRY, True)


@pytest.mark.parametrize("left", [True, False])
def test_relaunch_mode_unmatched_rate_limit_exits_usage_limited(tmp_path, monkeypatch, left):
    """Relaunch mode reads a `rate_limit` matching neither usage list as a
    wait-class usage limit and ends the session at the event, both with budget
    left (the engine relaunches) and at the cap (the engine pauses uncharged at
    once instead of after a stall grace).

    Ablation: drop the unmatched arm's relaunch-mode exit and the session
    stalls unlabeled after the wake nudges, as outside the mode."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("rate_limit", HTTP_429)]
    )
    result = adapter.wait_for_completion(
        _dev_handle(), _relaunch_spec(_dev_spec(tmp_path), left=left)
    )
    evidence = f"StopFailure(rate_limit): {HTTP_429}"
    (crumb,) = _lifecycle_events(adapter, "stop-failure-rate-limit-unmatched")
    assert (crumb["error"], crumb["relaunch_mode"]) == ("rate_limit", True)
    assert mux.sent == []
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == evidence
    assert result.parked_evidence == evidence
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets is None
    from bmad_loop.escalation import Action

    if left:
        decision = _decide_dev_relaunch(result)
        assert (decision.action, decision.uncharged) == (Action.RETRY, True)
    else:
        decision = _decide_dev_relaunch(result, usage_relaunches=3)
        assert decision.action == Action.PAUSE
        assert decision.usage_limit is not None


def test_unmatched_rate_limit_without_relaunch_mode_keeps_the_stall_timing(tmp_path, monkeypatch):
    """Outside relaunch mode an unmatched `rate_limit` stays an unclassified
    error: crumbed without `relaunch_mode`, no early exit, and the grace expiry
    stalls it unlabeled after the wake nudges."""
    adapter, mux = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("rate_limit", HTTP_429)]
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    (crumb,) = _lifecycle_events(adapter, "stop-failure-rate-limit-unmatched")
    assert "relaunch_mode" not in crumb
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    assert (result.status, result.parked, result.usage_limited) == ("stalled", False, None)
    assert _lifecycle_events(adapter, "quota-wait-skipped") == []


def test_relaunch_mode_at_the_cap_keeps_the_quota_wait(tmp_path, monkeypatch):
    """At the relaunch cap (`left` False) the pane's wait line admits the quota
    wait as in pause mode: the engine would only pause, so the session may as
    well wait out the reset."""
    q = _quota_adapter(tmp_path, monkeypatch)
    result = _drive_quota(
        q, _relaunch_spec(_quota_spec(tmp_path, timeout_s=120.0, cap_s=200.0), left=False)
    )
    assert len(_lifecycle_events(q.adapter, "quota-wait-started")) == 1
    assert _lifecycle_events(q.adapter, "quota-wait-skipped") == []
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == q.wait_evidence()
    assert result.quota_wait_s is not None and result.quota_wait_s > 0


def test_relaunch_left_skips_the_quota_wait_admission(tmp_path, monkeypatch):
    """Relaunch budget left: where the pane's wait line would admit the quota
    wait, the session ends stalled + usage-limited WAIT instead, crumbed
    `quota-wait-skipped` with `reason="usage-relaunch"`.

    Ablation: drop the admission's `usage_relaunch_left` exit and the wait opens
    (`quota-wait-started`)."""
    q = _quota_adapter(tmp_path, monkeypatch)
    result = _drive_quota(q, _relaunch_spec(_quota_spec(tmp_path)))
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []
    (skipped,) = _lifecycle_events(q.adapter, "quota-wait-skipped")
    assert skipped["reason"] == "usage-relaunch"
    assert skipped["evidence"] == q.wait_evidence()
    assert skipped["resets_at"] == QUOTA_RESETS
    assert q.clock["mono"] == 1090.0  # the admission tick, not a later one
    assert (result.status, result.parked) == ("stalled", True)
    assert result.usage_limited == q.wait_evidence()
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    assert not result.quota_wait_s  # no wait ever opened


def test_relaunch_skip_then_window_death_at_the_reprobe_keeps_the_pane_evidence(
    tmp_path, monkeypatch
):
    """Relaunch budget left, a pane-only wait line (no StopFailure latch, no
    quota wait opened), and a window that dies between the admission's pane
    look and the stall exit's liveness re-probe: the crash keeps the evidence
    read while it was alive, so the decider relaunches it uncharged.

    Ablation: drop the `usage_now` labels on `stall_exit`'s dead branch and this
    fails on `usage_limited is None`."""
    q = _quota_adapter(tmp_path, monkeypatch)
    probe = q.adapter._probe_liveness
    q.adapter._probe_liveness = lambda handle, site: (
        False if site == "stall" else probe(handle, site)
    )
    result = _drive_quota(q, _relaunch_spec(_quota_spec(tmp_path)))
    assert _lifecycle_events(q.adapter, "quota-wait-started") == []
    (skipped,) = _lifecycle_events(q.adapter, "quota-wait-skipped")
    assert skipped["reason"] == "usage-relaunch"
    assert (result.status, result.parked) == ("crashed", False)
    assert result.usage_limited == q.wait_evidence()
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets == QUOTA_RESETS
    (crumb,) = _lifecycle_events(q.adapter, "crash-relabeled")
    assert (crumb["kind"], crumb["error"]) == ("stall-exit", None)
    from bmad_loop.escalation import Action

    decision = _decide_dev_relaunch(result)
    assert (decision.action, decision.uncharged) == (Action.RETRY, True)


def test_relaunch_mode_unmatched_then_window_death_is_usage_limited(tmp_path, monkeypatch):
    """Relaunch mode, an unmatched `rate_limit`, and a window already dead at
    the exit's liveness re-probe: the funnel labels the crash a WAIT usage
    limit, so the decider relaunches it uncharged instead of charging a crash.

    Ablation: drop the unmatched arm of `_relabel_dead_window` and this fails on
    `usage_limited is None`."""
    adapter, _ = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("rate_limit", HTTP_429)],
        alive=lambda handle: False,
    )
    result = adapter.wait_for_completion(_dev_handle(), _relaunch_spec(_dev_spec(tmp_path)))
    assert (result.status, result.parked) == ("crashed", False)
    assert result.usage_limited == f"StopFailure(rate_limit): {HTTP_429}"
    assert result.usage_limit_class == USAGE_LIMIT_WAIT
    assert result.usage_limit_resets is None
    (crumb,) = _lifecycle_events(adapter, "crash-relabeled")
    assert (crumb["kind"], crumb["error"]) == ("unmatched", "rate_limit")
    from bmad_loop.escalation import Action

    decision = _decide_dev_relaunch(result)
    assert (decision.action, decision.uncharged) == (Action.RETRY, True)


def test_rate_limit_stop_failure_match_timeout_is_crumbed(tmp_path, monkeypatch):
    adapter, _ = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event("rate_limit", USAGE_CREDITS_LINE)]
    )
    monkeypatch.setattr(
        generic, "match_rows", lambda rows, pats, **kw: generic.MatchTimeout("p", "TimeoutError: x")
    )
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    failed = _lifecycle_events(adapter, "stop-failure-probe-failed")
    assert [f["reason"] for f in failed] == ["match-timeout", "match-timeout"]
    assert result.usage_limited is None
    assert _lifecycle_events(adapter, "stop-failure-rate-limit-unmatched")


def test_unmapped_stop_failure_error_is_crumbed(tmp_path, monkeypatch):
    """An `error` value the profile does not map (a newer CLI's): a visible
    degrade, and today's stall timing."""
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_stop_failure_event("brand_new_error")])
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    (crumb,) = _lifecycle_events(adapter, "stop-failure-unmapped")
    assert crumb["error"] == "brand_new_error"
    (seen,) = _lifecycle_events(adapter, "stop-failure")
    assert seen["action"] is None
    assert _stop_nudges(mux) == []
    assert _stall_nudges(mux) == [generic.STALL_NUDGE_TEXT] * 2
    assert result.stop_failure == "brand_new_error"


def test_stop_failure_without_an_error_reads_as_unknown(tmp_path, monkeypatch):
    adapter, mux = _parked_adapter(tmp_path, monkeypatch, [_stop_failure_event(None)], nudges=0)
    adapter._stop_nudges = 1
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert _stop_nudges(mux) == [generic.NUDGE_TEXT]  # claude maps unknown as transient
    assert result.stop_failure == "unknown"


def test_a_later_stop_clears_the_stop_failure_latch(tmp_path, monkeypatch):
    """The nudge recovered the turn: the next Stop completes the session as
    usual, and the cleared latch leaves `stop_failure` unset.

    Ablation: drop the Stop branch's latch clear and `stop_failure` survives."""
    adapter, mux = _parked_adapter(
        tmp_path,
        monkeypatch,
        [_stop_failure_event("server_error"), _stop_event("3-1-dev-1", "sess", None)],
    )
    adapter._stop_nudges = 1
    (tmp_path / "impl" / "spec-3-1-foo.md").write_text(_DONE_SPEC, encoding="utf-8")
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert mux.sent == [("@1", generic.NUDGE_TEXT)]
    assert result.status == "completed"
    assert result.stop_seen is True
    assert result.stop_failure is None


def test_the_wait_loop_asks_the_watcher_for_stop_failure(tmp_path, monkeypatch):
    """The production kind filter handed to `watcher.wait_for` must admit
    `StopFailure`; the scripted watchers above ignore `kinds`.

    Ablation: drop "StopFailure" from `generic.EVENT_KINDS` and this fails."""
    adapter, _ = _parked_adapter(tmp_path, monkeypatch, [], nudges=0)
    seen: list[set] = []
    inner = adapter.watcher

    class _Recording:
        def wait_for(self, task_id, kinds, timeout_s, since_ns=0):
            seen.append(set(kinds))
            return inner.wait_for(task_id, kinds, timeout_s, since_ns)

    adapter.watcher = _Recording()
    adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert seen
    assert "StopFailure" in seen[0]


@pytest.mark.parametrize("error", ["server_error", "billing_error", "rate_limit"])
def test_stop_failure_never_completes(tmp_path, monkeypatch, error):
    """A finished spec on disk does not let a StopFailure complete the session:
    only a Stop or window death vouches for a result."""
    adapter, _ = _parked_adapter(
        tmp_path, monkeypatch, [_stop_failure_event(error, USAGE_CREDITS_LINE)], nudges=0
    )
    adapter._stop_nudges = 1
    (tmp_path / "impl" / "spec-3-1-foo.md").write_text(_DONE_SPEC, encoding="utf-8")
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert result.status == "stalled"
    assert result.result_json is None
    assert result.stop_seen is False
    assert result.stop_failure == error


def test_profiles_without_a_stop_failure_map_only_crumb_it(tmp_path, monkeypatch):
    """A profile that maps no StopFailure error (every built-in but claude) reads
    any it is sent as unmapped: nothing typed, today's timing."""
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    monkeypatch.setattr(generic, "RESULT_POLL_S", 0.0)
    mux = _UnitMux()
    adapter, _ = make_dev_adapter(tmp_path, profile_name="codex", mux=mux)
    assert adapter._stop_failure_types == {}
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter._window_alive = lambda handle: True
    clock = _frozen_stall_clock(monkeypatch)

    def on_call(n):
        if n > 1:
            clock["t"] += 11.0

    adapter.watcher = _ScriptedWatcher([_stop_failure_event("server_error")], on_call=on_call)
    result = adapter.wait_for_completion(_dev_handle(), _dev_spec(tmp_path))
    assert mux.sent == []
    assert _lifecycle_events(adapter, "stop-failure-unmapped")
    assert result.status == "stalled"


# The classifier half (#865): a parked StopFailure result keeps its own evidence.


def test_classify_env_fault_skips_the_tail_scan_for_a_parked_stop_failure(tmp_path):
    """A session parked on an account StopFailure whose pane log ALSO holds an
    env-fault line: the tail is not scanned, so the result stays parked and the
    pause reason names `StopFailure(<error>)`, not the transport line.

    Ablation: drop the `stop_failure` skip and env_fault comes back True."""
    adapter = make_adapter(tmp_path)
    _write_task_log(adapter, b"API Error: Unable to connect to API (ConnectionRefused)\n")
    handle = SessionHandle(task_id=_ENV_FAULT_TASK, native_id="@1")
    parked = SessionResult(
        status="stalled",
        parked=True,
        parked_evidence="StopFailure(billing_error): Credit balance is too low",
        stop_failure="billing_error",
    )
    spec = make_spec(adapter.run_dir, task_id=_ENV_FAULT_TASK)
    result = adapter._classify_env_fault(handle, spec, parked)
    assert result == parked
    events = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert [e["event"] for e in events] == ["env-fault-classified"]
    assert events[0]["skipped"] == "stop-failure"
    assert events[0]["stop_failure"] == "billing_error"
    # The control: the same log without the StopFailure is an env fault.
    plain = adapter._classify_env_fault(
        handle, spec, dataclasses.replace(parked, stop_failure=None)
    )
    assert plain.env_fault is True


def test_classify_env_fault_usage_shortcut_still_wins_over_a_stop_failure(tmp_path):
    """A BLOCKED rate_limit StopFailure is usage-limited: the veto-exempt usage
    shortcut stamps env_fault ahead of the StopFailure skip."""
    adapter = make_adapter(tmp_path)
    evidence = "StopFailure(rate_limit) message matched 'x': y"
    handle = SessionHandle(task_id=_ENV_FAULT_TASK, native_id="@1")
    live = SessionResult(
        status="stalled",
        parked=True,
        parked_evidence=evidence,
        usage_limited=evidence,
        usage_limit_class=USAGE_LIMIT_BLOCKED,
        stop_failure="rate_limit",
    )
    spec = make_spec(adapter.run_dir, task_id=_ENV_FAULT_TASK)
    result = adapter._classify_env_fault(handle, spec, live)
    assert result.env_fault is True
    assert result.env_fault_evidence == evidence
    (crumb,) = _lifecycle_lines(adapter, _ENV_FAULT_TASK)
    assert crumb["usage_limited"] is True
    assert "skipped" not in crumb
