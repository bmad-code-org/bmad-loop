"""Codex trust is checked at the same executable and directory as a session."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import git, install_bmad_config, windows_relay_builder, write_script_launcher

from bmad_loop import cli, codex_trust, envvars, probe, runs, sanitize, verify
from bmad_loop.adapters.profile import ProfileError, get_profile
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.install import _hook_command, merge_hooks


def _config(root: Path, commands: dict[str, str] | None = None) -> dict:
    profile = get_profile("codex")
    if commands is None:
        commands = {
            event: _hook_command(root, profile, event) for event in ("SessionStart", "Stop")
        }
    data, _ = merge_hooks({}, commands, profile.hooks.dialect)
    path = root / profile.hooks.config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def _rpc(root: Path, data: dict, status: str = "trusted") -> dict:
    hooks = [
        {
            "sourcePath": str((root / ".codex/hooks.json").resolve()),
            "eventName": event[0].lower() + event[1:],
            "handlerType": "command",
            "command": data["hooks"][event][0]["hooks"][0]["command"],
            "enabled": True,
            "trustStatus": status,
        }
        for event in ("SessionStart", "Stop")
    ]
    return {"data": [{"cwd": str(root.resolve()), "errors": [], "warnings": [], "hooks": hooks}]}


@pytest.mark.parametrize("event", ["SessionStart", "Stop"])
def test_trust_rejects_old_script_command_for_each_required_event(tmp_path, monkeypatch, event):
    data = _config(tmp_path)
    data["hooks"][event][0]["hooks"][0][
        "command"
    ] = f"python3 {tmp_path / '.bmad-loop/bmad_loop_hook.py'} {event}"
    (tmp_path / ".codex/hooks.json").write_text(json.dumps(data))
    monkeypatch.setattr(
        codex_trust,
        "_hooks_list",
        lambda *_: pytest.fail("an old command must not be queried as current trust"),
    )
    result = codex_trust.project_hook_trust(tmp_path, get_profile("codex"))
    assert result.status == "untrusted" and "relay" in result.reason


def test_trust_ignores_unrelated_command_containing_bmad_loop(tmp_path, monkeypatch):
    data = _config(tmp_path)
    data["hooks"]["Stop"][0]["hooks"].append(
        {"type": "command", "command": "echo /tools/bmad-loop/notice"}
    )
    (tmp_path / ".codex/hooks.json").write_text(json.dumps(data))
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, data))
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "trusted"


def test_trust_rejects_installed_relay_at_wrong_path(tmp_path, monkeypatch):
    data = _config(tmp_path)
    data["hooks"]["Stop"][0]["hooks"][0]["command"] = "/old/bin/bmad-loop relay Stop"
    (tmp_path / ".codex/hooks.json").write_text(json.dumps(data))
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: pytest.fail("wrong relay path"))
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "untrusted"


def test_trust_reads_backslash_windows_relay_as_stale_and_forward_slash_as_current(
    tmp_path, monkeypatch
):
    """After #773 the expected Windows relay names its executable with forward
    slashes. A pre-#773 backslash registration (broken under Git Bash anyway) is
    still recognized as the relay but differs from the command init writes now:
    it reads untrusted — re-run init — without querying Codex or raising."""
    windows_exe = r"C:\Users\me\.local\bin\bmad-loop.exe"
    build = windows_relay_builder(monkeypatch, tmp_path, windows_exe)
    monkeypatch.setattr(codex_trust, "_hook_command", build)
    old = _config(tmp_path, {e: rf"{windows_exe} relay {e}" for e in ("SessionStart", "Stop")})
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: pytest.fail("stale relay"))
    result = codex_trust.project_hook_trust(tmp_path, get_profile("codex"))
    assert result.status == "untrusted" and "not usable" in result.reason

    profile = get_profile("codex")
    current = _config(tmp_path, {e: build(tmp_path, profile, e) for e in ("SessionStart", "Stop")})
    assert current != old
    assert current["hooks"]["Stop"][0]["hooks"][0]["command"] == (
        "C:/Users/me/.local/bin/bmad-loop.exe relay Stop"
    )
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, current))
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "trusted"


def _committed_hooks(project: ProjectPaths) -> tuple[Path, dict]:
    root = project.project
    data = _config(root)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "hooks")
    return root, data


def _stub_codex(monkeypatch, reply: dict, cwd: Path) -> None:
    reply["data"][0]["cwd"] = str(cwd.resolve())
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: reply)


def test_trust_accepts_main_checkout_hook_path_in_linked_worktree(project, tmp_path, monkeypatch):
    """Codex resolves a linked worktree to the main checkout and reports its hooks.json."""
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    assert (worktree / ".git").is_file()
    _stub_codex(monkeypatch, _rpc(main, data), worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "trusted", result.reason


def test_trust_rejects_unrelated_hook_path_in_linked_worktree(project, tmp_path, monkeypatch):
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    # a usable hook file at the unrelated path, so only the source-path gate
    # (not `_alternate_config_fault`) can reject it
    _config(tmp_path / "elsewhere")
    _stub_codex(monkeypatch, _rpc(tmp_path / "elsewhere", data), worktree)
    assert codex_trust.project_hook_trust(worktree, get_profile("codex")).status == "untrusted"


def test_trust_rejects_parent_hook_path_in_bare_repository_worktree(project, tmp_path, monkeypatch):
    """A bare `repo.git` common dir is not named `.git`: Codex reads the worktree's own
    hooks, so a valid hook file in the bare repository's parent is not accepted."""
    main, _ = _committed_hooks(project)
    bare = tmp_path / "x" / "repo.git"
    git(main, "clone", "-q", "--bare", str(main), str(bare))
    worktree = tmp_path / "x" / "wt"
    git(bare, "worktree", "add", "-q", str(worktree), "main")
    parent_data = _config(tmp_path / "x")
    _stub_codex(monkeypatch, _rpc(tmp_path / "x", parent_data), worktree)
    assert codex_trust.project_hook_trust(worktree, get_profile("codex")).status == "untrusted"


def test_trust_accepts_parent_of_bare_repository_named_dot_git_as_codex_does(
    project, tmp_path, monkeypatch
):
    """A Codex 0.175 `hooks/list` probe maps a worktree of a bare repository named
    `P/.git` to `P/.codex/hooks.json`, so that path is the file Codex loads."""
    main, _ = _committed_hooks(project)
    parent = tmp_path / "x"
    parent.mkdir()
    git(main, "clone", "-q", "--bare", str(main), str(parent / ".git"))
    worktree = tmp_path / "wt"
    git(parent / ".git", "worktree", "add", "-q", str(worktree), "main")
    data = _config(parent)
    _stub_codex(monkeypatch, _rpc(parent, data), worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "trusted", result.reason

    # No git fault in this layout: a missing parent file reads untrusted, not unverifiable.
    (parent / ".codex/hooks.json").unlink()
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "untrusted", result.reason


def test_trust_rejects_main_hook_path_for_separate_git_dir_worktree(project, tmp_path, monkeypatch):
    """A `--separate-git-dir` common dir is not named `.git`: Codex reads the worktree's own file."""
    main, data = _committed_hooks(project)
    (tmp_path / "G").mkdir()  # git creates the git dir but not its parent
    # re-initializing the sandbox copy moves its git dir out and leaves a gitfile
    git(main, "init", "-q", "--separate-git-dir", str(tmp_path / "G" / "repo.git"))
    assert (main / ".git").is_file()
    assert codex_trust.worktree_hook_root(main) is None
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    _stub_codex(monkeypatch, _rpc(main, data), worktree)
    assert codex_trust.project_hook_trust(worktree, get_profile("codex")).status == "untrusted"


def test_trust_maps_nested_project_offset_in_linked_worktree(project, tmp_path, monkeypatch):
    """Codex strips the toplevel, not the project, before joining the main checkout."""
    root = project.project
    data = _config(root / "app")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "nested hooks")
    worktree = tmp_path / "wt"
    git(root, "worktree", "add", "-q", "-b", "wt", str(worktree))
    _stub_codex(monkeypatch, _rpc(root / "app", data), worktree / "app")
    result = codex_trust.project_hook_trust(worktree / "app", get_profile("codex"))
    assert result.status == "trusted", result.reason


def test_trust_names_missing_main_checkout_hooks_in_linked_worktree(project, tmp_path, monkeypatch):
    """Codex lists no hooks when the mapped main-checkout file is missing; say where it looked."""
    main = project.project
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    data = _config(worktree)
    assert not (main / ".codex/hooks.json").exists()
    reply = _rpc(main, data)
    reply["data"][0]["hooks"] = []
    _stub_codex(monkeypatch, reply, worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "untrusted"
    assert str(main.resolve() / ".codex" / "hooks.json") in result.reason
    assert "init --cli codex" in result.reason


def test_trust_names_the_main_checkout_only_for_a_linked_worktree(project, tmp_path, monkeypatch):
    """A caller naming where to accept trust reads the main checkout off the
    verdict; the main checkout itself maps to itself and names none."""
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    _stub_codex(monkeypatch, _rpc(main, data, status="untrusted"), worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "untrusted"
    assert result.main_checkout == main.resolve()

    _stub_codex(monkeypatch, _rpc(main, data, status="untrusted"), main)
    result = codex_trust.project_hook_trust(main, get_profile("codex"))
    assert result.status == "untrusted"
    assert result.main_checkout is None


def _fail_for(monkeypatch, method: str, target: Path) -> None:
    """Make ``Path.<method>`` raise PermissionError for ``target`` only."""
    real = getattr(Path, method)

    def guarded(self, *args, **kwargs):
        if os.path.normcase(str(self)) == os.path.normcase(str(target)):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, guarded)


def test_trust_is_unverifiable_when_the_mapped_hook_file_cannot_be_stat(
    project, tmp_path, monkeypatch
):
    """A stat fault on the mapped main-checkout file is no confirmed absence: the
    oracle reports it unverifiable instead of raising out of the trust query.

    Ablation: put back `not mapped.is_file()` and PermissionError escapes."""
    main = project.project
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    data = _config(worktree)
    reply = _rpc(main, data)
    reply["data"][0]["hooks"] = []
    _stub_codex(monkeypatch, reply, worktree)
    _fail_for(monkeypatch, "stat", main.resolve() / ".codex" / "hooks.json")
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "unverifiable", result.reason
    assert "PermissionError" in result.reason and "does not exist" not in result.reason


def test_trust_is_unverifiable_when_the_main_checkout_hook_file_cannot_be_read(
    project, tmp_path, monkeypatch
):
    """A read fault on the hook file Codex loaded is not reported as a content
    mismatch ("differs"): the verdict is unverifiable and names the error."""
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    _stub_codex(monkeypatch, _rpc(main, data), worktree)
    _fail_for(monkeypatch, "read_text", main.resolve() / ".codex" / "hooks.json")
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "unverifiable", result.reason
    assert "PermissionError" in result.reason and "differs" not in result.reason


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path separators and case")
def test_trust_matches_source_path_with_windows_separators(project, tmp_path, monkeypatch):
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    reply = _rpc(main, data)
    source = str((main / ".codex/hooks.json").resolve()).replace("\\", "/")
    source = source[0].swapcase() + source[1:]
    for hook in reply["data"][0]["hooks"]:
        hook["sourcePath"] = source
    _stub_codex(monkeypatch, reply, worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "trusted", result.reason


def test_trust_names_the_mapped_hook_file_by_our_spelling(project, tmp_path, monkeypatch):
    """Codex may spell the mapped hook file differently from us (Windows: other
    separators or drive case; here a `.` segment). The "differs" verdict names our
    spelling, which the probe's redaction labels, not Codex's.

    Ablation: pass `hook["sourcePath"]` to `_alternate_config_fault` again and
    Codex's spelling reaches the reason unlabeled."""
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    (main / ".codex/hooks.json").write_text("{}", encoding="utf-8")
    reply = _rpc(main, data)
    source = str(main.resolve() / ".codex") + "/./hooks.json"
    for hook in reply["data"][0]["hooks"]:
        hook["sourcePath"] = source
    _stub_codex(monkeypatch, reply, worktree)
    result = codex_trust.project_hook_trust(worktree, get_profile("codex"))
    assert result.status == "untrusted", result.reason
    assert "differs" in result.reason and source not in result.reason
    assert str(main.resolve() / ".codex" / "hooks.json") in result.reason
    redacted = probe._redacted_trust_reason(
        result.reason, worktree, result.main_checkout, "project checkout"
    )
    assert f"<main checkout>{os.sep}.codex{os.sep}hooks.json" in redacted


def test_worktree_hook_root_follows_codex_layouts(project, tmp_path):
    main = project.project
    assert codex_trust.worktree_hook_root(main) == main.resolve()
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    assert codex_trust.worktree_hook_root(worktree) == main.resolve()
    bare = tmp_path / "x" / "repo.git"
    git(main, "clone", "-q", "--bare", str(main), str(bare))
    bare_worktree = tmp_path / "x" / "wt"
    git(bare, "worktree", "add", "-q", str(bare_worktree), "main")
    assert codex_trust.worktree_hook_root(bare_worktree) is None
    plain = tmp_path / "plain"
    plain.mkdir()
    assert codex_trust.worktree_hook_root(plain) is None


def test_trust_rejects_startup_excluding_matcher_in_main_checkout_hooks(
    project, tmp_path, monkeypatch
):
    """The main checkout's file is the one Codex loads, so its matcher is checked too."""
    main, data = _committed_hooks(project)
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    _stub_codex(monkeypatch, _rpc(main, data), worktree)
    assert codex_trust.project_hook_trust(worktree, get_profile("codex")).status == "trusted"

    data["hooks"]["SessionStart"][0]["matcher"] = "^resume$"
    (main / ".codex/hooks.json").write_text(json.dumps(data), encoding="utf-8")
    assert codex_trust.project_hook_trust(worktree, get_profile("codex")).status == "untrusted"


def test_trust_is_unverifiable_when_git_layout_is_unreadable(project, monkeypatch):
    main, data = _committed_hooks(project)

    def fail(*_):
        raise codex_trust.GitError("boom")

    _stub_codex(monkeypatch, _rpc(main / "elsewhere", data), main)
    monkeypatch.setattr(codex_trust, "git_common_dir", fail)
    result = codex_trust.project_hook_trust(main, get_profile("codex"))
    assert result.status == "unverifiable" and "git" in result.reason
    assert "boom" in result.reason
    assert result.layout_fault == "boom"


@pytest.mark.parametrize(
    "fault",
    [OSError(40, "Too many levels of symbolic links"), RuntimeError("Symlink loop from '/x'")],
)
def test_trust_reports_an_unresolvable_common_dir_as_a_layout_fault(project, monkeypatch, fault):
    """`git_common_dir` resolves the path git printed; a filesystem fault there is
    a layout fault (unverifiable, carried on the result), not an escaping crash
    that would mark the run crashed instead of pausing the unit.

    Ablation: narrow `_hook_source_paths`' except to (GitError, ValueError) and the
    fault escapes `project_hook_trust`, so this fails."""
    main, data = _committed_hooks(project)

    def fail(*_):
        raise fault

    _stub_codex(monkeypatch, _rpc(main / "elsewhere", data), main)
    monkeypatch.setattr(codex_trust, "git_common_dir", fail)
    result = codex_trust.project_hook_trust(main, get_profile("codex"))
    assert result.status == "unverifiable"
    assert "could not read the git layout" in result.reason
    assert result.layout_fault is not None and str(fault) in result.layout_fault


def test_trust_carries_a_layout_fault_on_any_verdict(project, monkeypatch):
    """A git fault met while reading the layout rides on the result even when the
    verdict does not name it (here: the worktree's own hooks are stale), so the
    escalation text can reuse it instead of probing git again."""
    main, data = _committed_hooks(project)

    def fail(*_):
        raise verify.GitTimeoutError("git timed out")

    _stub_codex(monkeypatch, _rpc(main, data, status="untrusted"), main)
    monkeypatch.setattr(codex_trust, "git_common_dir", fail)
    result = codex_trust.project_hook_trust(main, get_profile("codex"))
    assert result.status == "untrusted" and "stale" in result.reason
    assert result.layout_fault == "git timed out"


def test_trust_reads_no_git_layout_when_the_own_hook_file_is_trusted(project, monkeypatch):
    """Codex trusting the relays in the queried directory's own hook file settles
    the verdict, so the git layout is not read: a layout fault there would cost its
    timeout and then be dropped by every caller of a trusted verdict.

    Ablation: delete the own-path short-circuit in `project_hook_trust` and the
    layout is read (one call), so this fails."""
    main, data = _committed_hooks(project)
    calls: list[Path] = []

    def fail(cwd):
        calls.append(cwd)
        raise verify.GitTimeoutError("git timed out")

    _stub_codex(monkeypatch, _rpc(main, data), main)
    monkeypatch.setattr(codex_trust, "git_common_dir", fail)
    result = codex_trust.project_hook_trust(main, get_profile("codex"))
    assert result.status == "trusted"
    assert calls == []
    assert result.layout_fault is None and result.main_checkout is None


def test_trust_degrades_when_installed_relay_disappears(tmp_path, monkeypatch):
    _config(tmp_path)

    def missing(*_args):
        raise ProfileError("installed bmad-loop command is unavailable")

    monkeypatch.setattr(codex_trust, "_hook_command", missing)
    result = codex_trust.project_hook_trust(tmp_path, get_profile("codex"))
    assert result.status == "unverifiable"
    assert "installed relay unavailable" in result.reason


def test_scripted_app_server_executes_request_sequence_and_reads_environment(tmp_path):
    """An actual zero-token child parses initialize and hooks/list, not a mocked RPC."""
    data = _config(tmp_path)
    reply = _rpc(tmp_path, data)
    log = tmp_path / "requests.json"
    script = write_script_launcher(
        tmp_path,
        "codex-stub",
        "import json, os, sys\n"
        "requests = []\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line); requests.append(msg)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
        "    if msg.get('method') == 'hooks/list':\n"
        "        assert os.environ['CODEX_HOME'] == 'test-home'\n"
        f"        open({str(log)!r}, 'w').write(json.dumps(requests))\n"
        f"        print(json.dumps({{'id': 2, 'result': {reply!r}}}), flush=True)\n",
    )
    profile = replace(get_profile("codex"), binary=str(script), env={"CODEX_HOME": "test-home"})
    result = codex_trust.project_hook_trust(tmp_path, profile)
    assert result.status == "trusted", result.reason
    requests = json.loads(log.read_text(encoding="utf-8"))
    assert [item["method"] for item in requests] == ["initialize", "initialized", "hooks/list"]
    assert requests[-1]["params"]["cwds"] == [str(tmp_path.resolve())]


def test_trust_resolves_codex_cmd_shim_before_spawning(tmp_path, monkeypatch):
    data = _config(tmp_path)
    resolved = r"C:\Program Files\nodejs\codex.cmd"
    profile = replace(get_profile("codex"), env={"PATH": r"C:\Program Files\nodejs"})

    def which(binary, *, path=None):
        assert binary == "codex"
        assert path == profile.env["PATH"]
        return resolved

    monkeypatch.setattr(codex_trust.shutil, "which", which)

    def hooks_list(binary, cwd, env):
        assert binary == resolved
        assert cwd == tmp_path
        return _rpc(tmp_path, data)

    monkeypatch.setattr(codex_trust, "_hooks_list", hooks_list)
    assert codex_trust.project_hook_trust(tmp_path, profile).status == "trusted"


@pytest.mark.parametrize(
    "error",
    [OSError("spawn"), ValueError("closed"), TimeoutError("slow"), subprocess.SubprocessError()],
)
def test_failed_hooks_list_query_reports_the_exported_query_failure_reason(
    tmp_path, monkeypatch, error
):
    """The worktree gate retries a failed query once by matching this exported
    constant (DW-341), so the except arm must return exactly it.

    Ablation: return a different string literal from the except arm and this fails
    (and the gate's retry silently stops firing)."""
    _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_a, **_k: "/fake/codex")

    def hooks_list(*_a):
        raise error

    monkeypatch.setattr(codex_trust, "_hooks_list", hooks_list)
    result = codex_trust.project_hook_trust(tmp_path, get_profile("codex"))
    assert result == codex_trust.TrustResult("unverifiable", codex_trust.QUERY_FAILED_REASON)


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("start-modified", "untrusted"),
        ("start-untrusted", "untrusted"),
        ("start-omitted", "untrusted"),
        ("modified", "untrusted"),
        ("untrusted", "untrusted"),
        ("disabled", "untrusted"),
        ("omitted", "untrusted"),
        ("wrong-command", "untrusted"),
        ("malformed-status", "unverifiable"),
        ("wrong-source", "untrusted"),
    ],
)
def test_trust_refuses_stale_or_unmatched_relay(tmp_path, monkeypatch, mutation, expected):
    data = _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    result = _rpc(tmp_path, data)
    hooks = result["data"][0]["hooks"]
    if mutation == "start-modified":
        hooks[0]["trustStatus"] = "modified"
    elif mutation == "start-untrusted":
        hooks[0]["trustStatus"] = "untrusted"
    elif mutation == "start-omitted":
        hooks.pop(0)
    elif mutation == "modified":
        hooks[1]["trustStatus"] = "modified"
    elif mutation == "untrusted":
        hooks[1]["trustStatus"] = "untrusted"
    elif mutation == "disabled":
        hooks[1]["enabled"] = False
    elif mutation == "omitted":
        hooks.pop()
    elif mutation == "wrong-command":
        hooks[1]["command"] = "echo unrelated"
    elif mutation == "malformed-status":
        hooks[1]["trustStatus"] = []
    elif mutation == "wrong-source":
        hooks[1]["sourcePath"] = "/tmp/other/hooks.json"
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: result)
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == expected


def test_trust_refuses_relay_for_old_checkout_and_startup_excluding_matcher(tmp_path, monkeypatch):
    data = _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, data))
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "trusted"

    data["hooks"]["SessionStart"][0]["matcher"] = "^resume$"
    (tmp_path / ".codex/hooks.json").write_text(json.dumps(data), encoding="utf-8")
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "untrusted"

    data["hooks"]["SessionStart"][0].pop("matcher")
    data["hooks"]["Stop"][0]["hooks"][0][
        "command"
    ] = f"python3 {tmp_path / 'old-checkout/.bmad-loop/bmad_loop_hook.py'} Stop"
    (tmp_path / ".codex/hooks.json").write_text(json.dumps(data), encoding="utf-8")
    assert codex_trust.project_hook_trust(tmp_path, get_profile("codex")).status == "untrusted"


def test_missing_profile_stop_and_unsupported_launch_args_fail_closed(tmp_path, monkeypatch):
    data = _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, data))
    profile = get_profile("codex")
    assert (
        codex_trust.project_hook_trust(tmp_path, replace(profile, launch_args=("-c", "x=1"))).status
        == "unverifiable"
    )
    assert (
        codex_trust.project_hook_trust(
            tmp_path, replace(profile, bypass_args=("-C", "other"))
        ).status
        == "unverifiable"
    )
    assert (
        codex_trust.project_hook_trust(
            tmp_path, replace(profile, env={"CODEX_HOME": "another"})
        ).status
        == "trusted"
    )
    config_path = tmp_path / profile.hooks.config_path
    config_path.write_text(json.dumps({"hooks": {"SessionStart": data["hooks"]["SessionStart"]}}))
    assert codex_trust.project_hook_trust(tmp_path, profile).status == "untrusted"
    config_path.write_text(json.dumps(data))
    assert (
        codex_trust.project_hook_trust(
            tmp_path,
            replace(profile, hooks=replace(profile.hooks, events={"SessionStart": "SessionStart"})),
        ).status
        == "untrusted"
    )


def test_validate_names_untrusted_hook_with_and_without_worktree_isolation(
    project, monkeypatch, capsys
):
    from bmad_loop.install import install_into

    install_bmad_config(project)
    install_into(project.project, clis=("codex",))
    capsys.readouterr()
    policy = project.project / ".bmad-loop/policy.toml"
    policy.write_text('[adapter]\nname = "codex"\n', encoding="utf-8")
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_args, **_kwargs: codex_trust.TrustResult("untrusted", "hook trust stale"),
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    out, err = capsys.readouterr()
    assert out, err
    doc = json.loads(out)
    findings = [f for f in doc["findings"] if f["check"] == "hooks.trust"]
    assert len(findings) == 1 and findings[0]["severity"] == "problem"
    assert "hook trust stale" in findings[0]["message"]

    policy.write_text(
        '[adapter]\nname = "codex"\n[scm]\nisolation = "worktree"\n', encoding="utf-8"
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    doc = json.loads(capsys.readouterr().out)
    findings = [f for f in doc["findings"] if f["check"] == "hooks.trust"]
    assert len(findings) == 1 and findings[0]["severity"] == "problem"
    # a normal repository's unit worktrees use the main checkout's hooks and
    # trust, so isolation queries Codex here instead of failing outright
    assert "hook trust stale" in findings[0]["message"]


_WORKTREE_POLICY = '[adapter]\nname = "codex"\n[scm]\nisolation = "worktree"\n'


def test_validate_in_place_skips_the_trust_query_after_git_timed_out(project, monkeypatch, capsys):
    """Without isolation the trust query still reads the git layout (the linked
    worktree mapping), so after a git timeout validate reports trust unverifiable
    instead of paying another full timeout.

    Ablation: limit the `git_answers` guard to worktree isolation and the stubbed
    query fails it."""
    from bmad_loop import verify

    _codex_validate_project(project, '[adapter]\nname = "codex"\n')
    capsys.readouterr()

    def hung(*_args, **_kwargs):
        raise verify.GitTimeoutError("git status timed out after 120s")

    monkeypatch.setattr(verify, "worktree_clean", hung)
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: pytest.fail("validate must not query Codex trust after a git timeout"),
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = _trust_finding(capsys)
    assert finding["severity"] == "problem", finding
    assert "git did not answer" in finding["message"]


def test_scan_scrubs_the_home_path_from_a_trust_reason(tmp_path, monkeypatch):
    """A trust reason can name a main checkout under the home directory; the scan
    scrubs it at collection, so both renderers still emit the report instead of
    refusing it as a leak."""
    home = os.path.expanduser("~")
    if not home or home in ("~", "/"):
        pytest.skip("no home directory to leak")
    reason = (
        f"hook trust: Codex reads this linked worktree's hooks from {home}/main/.codex/"
        "hooks.json, which does not exist; run `bmad-loop init --cli codex` in the main checkout"
    )
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: codex_trust.TrustResult("untrusted", reason),
    )
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    scanned = probe.scan(
        cli="codex", profile=get_profile("codex"), project=tmp_path, hints=probe.Hints()
    )
    warning = next(w for w in scanned.warnings if "Codex hook trust" in w)
    assert home not in warning and "~/main/.codex/hooks.json" in warning
    probe.render_markdown(scanned)
    probe.render_json(scanned)


def test_scan_redacts_a_main_checkout_outside_the_current_home(tmp_path, monkeypatch):
    """A main checkout under another account's home is not the current home, so
    scrub_text alone leaves it and the renderers' leak re-scan would refuse the
    whole report: the scan replaces the checkout paths it knows with labels.

    Ablation: render the reason with `sanitize.scrub_text(trust.reason)` alone and
    both renderers raise."""
    main = Path("/home/zz-other-account/main")
    reason = (
        f"hook trust: Codex reads this linked worktree's hooks from "
        f"{main / '.codex' / 'hooks.json'}, which does not exist; run "
        "`bmad-loop init --cli codex` in the main checkout"
    )
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: codex_trust.TrustResult("untrusted", reason, main_checkout=main),
    )
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    scanned = probe.scan(
        cli="codex", profile=get_profile("codex"), project=tmp_path, hints=probe.Hints()
    )
    warning = next(w for w in scanned.warnings if "Codex hook trust" in w)
    assert "zz-other-account" not in warning
    assert f"<main checkout>{os.sep}.codex{os.sep}hooks.json" in warning
    probe.render_markdown(scanned)
    probe.render_json(scanned)


@pytest.mark.parametrize(
    ("main_checkout", "where"),
    [(None, "the project checkout"), (Path("/srv/main"), "the main checkout")],
)
def test_scan_points_stale_trust_at_the_checkout_codex_applies(
    tmp_path, monkeypatch, main_checkout, where
):
    """A linked worktree takes the main checkout's hook trust, so the next step
    sends the operator there; other layouts keep the project checkout."""
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: codex_trust.TrustResult(
            "untrusted",
            "hook trust is stale for Stop; accept hooks in Codex",
            main_checkout=main_checkout,
        ),
    )
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    scanned = probe.scan(
        cli="codex", profile=get_profile("codex"), project=tmp_path, hints=probe.Hints()
    )
    assert f"Open Codex in {where} and accept its hook trust prompt" in scanned.next_steps


def test_validate_worktree_isolation_skips_the_layout_probe_after_git_timed_out(
    project, monkeypatch, capsys
):
    """A git that did not return for the clean-tree probe would cost another full
    timeout per probe: under worktree isolation validate reports trust unverifiable
    without reading the layout or querying Codex.

    Ablation: drop the `git_answers` guard and the stubbed layout probe fails it."""
    from bmad_loop import verify

    _codex_validate_project(project, _WORKTREE_POLICY)
    capsys.readouterr()

    def hung(*_args, **_kwargs):
        raise verify.GitTimeoutError("git status timed out after 120s")

    monkeypatch.setattr(verify, "worktree_clean", hung)
    monkeypatch.setattr(
        codex_trust,
        "worktree_hook_root",
        lambda _p: pytest.fail("validate must not probe git again after a timeout"),
    )
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_k: pytest.fail("validate must not query Codex trust here"),
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = _trust_finding(capsys)
    assert finding["severity"] == "problem", finding
    assert "git did not answer" in finding["message"]


def _trust_finding(capsys) -> dict:
    doc = json.loads(capsys.readouterr().out)
    findings = [f for f in doc["findings"] if f["check"] == "hooks.trust"]
    assert len(findings) == 1, doc["findings"]
    return findings[0]


def test_validate_worktree_isolation_queries_main_checkout_trust(project, monkeypatch, capsys):
    """Under worktree isolation a normal repository's units inherit the main
    checkout's Codex hooks and trust, so validate reports the real verdict there.

    Ablation: restore the unconditional isolation failure and the finding is a
    problem with no query, so this fails."""
    _codex_validate_project(project, _WORKTREE_POLICY)
    capsys.readouterr()
    queried = []

    def trust(path, _profile):
        queried.append(path)
        return codex_trust.TrustResult("trusted", "hook trust current")

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = _trust_finding(capsys)
    assert finding["severity"] == "ok", finding
    assert queried == [project.project]


@pytest.mark.parametrize(
    ("root", "expected"),
    [
        (None, "own Codex trust grant"),
        (codex_trust.GitError("fatal: broken gitfile"), "could not read the git layout"),
        (RuntimeError("Symlink loop from '/x/.git'"), "could not read the git layout"),
    ],
    ids=["no-shared-root", "git-fault", "resolve-fault"],
)
def test_validate_worktree_isolation_without_shared_root_stays_unverifiable(
    project, monkeypatch, capsys, root, expected
):
    """Bare `*.git`, `--separate-git-dir` and submodule layouts keep per-worktree
    trust (and a git fault leaves the layout unknown): no query at the project
    vouches for a unit worktree, so validate fails without querying."""
    _codex_validate_project(project, _WORKTREE_POLICY)
    capsys.readouterr()

    def hook_root(_project):
        if isinstance(root, Exception):
            raise root
        return root

    queried = []
    monkeypatch.setattr(codex_trust, "worktree_hook_root", hook_root)
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *args, **_kwargs: (
            queried.append(args) or codex_trust.TrustResult("trusted", "hook trust current")
        ),
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = _trust_finding(capsys)
    assert finding["severity"] == "problem", finding
    assert expected in finding["message"]
    assert queried == []


def test_validate_trusts_main_checkout_hooks_from_a_linked_worktree_project(
    project, tmp_path, monkeypatch, capsys
):
    """Validate run in a linked worktree accepts the main checkout's hook config,
    as Codex reports it, through the real trust check (only Codex is stubbed)."""
    _codex_validate_project(project, _WORKTREE_POLICY)
    main = project.project
    git(main, "add", "-A")
    # the worktree checks out its own copy of both (a global gitignore may carry .codex/)
    git(main, "add", "-f", ".codex/hooks.json", ".bmad-loop/policy.toml")
    git(main, "commit", "-q", "-m", "codex install")
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    data = json.loads((main / ".codex/hooks.json").read_text(encoding="utf-8"))
    _stub_codex(monkeypatch, _rpc(main, data), worktree)
    capsys.readouterr()
    cli.main(["validate", "--project", str(worktree), "--json"])
    finding = _trust_finding(capsys)
    assert finding["severity"] == "ok", finding


def test_validate_trust_query_uses_selected_project(project, tmp_path, monkeypatch, capsys):
    from bmad_loop.install import install_into

    install_bmad_config(project)
    install_into(project.project, clis=("codex",))
    capsys.readouterr()
    (project.project / ".bmad-loop/policy.toml").write_text(
        '[adapter]\nname = "codex"\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    queried = []

    def trust(path, _profile):
        queried.append(path)
        return codex_trust.TrustResult("trusted", "hook trust current")

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = next(
        f for f in json.loads(capsys.readouterr().out)["findings"] if f["check"] == "hooks.trust"
    )
    assert finding["severity"] == "ok"
    assert queried == [project.project]


_SANDBOXED_ONLY_POSIX = pytest.mark.skipif(
    sys.platform == "win32", reason="the packaged codex sandboxed mode maps linux/darwin only"
)


def _codex_validate_project(project, policy_text):
    from bmad_loop.install import install_into

    install_bmad_config(project)
    install_into(project.project, clis=("codex",))
    (project.project / ".bmad-loop/policy.toml").write_text(policy_text, encoding="utf-8")


@_SANDBOXED_ONLY_POSIX
def test_validate_trust_query_uses_each_roles_permission_mode_launch(project, monkeypatch, capsys):
    """Validate queries the profile the run launches: under a sandboxed
    permission_mode that is the mode's args, not the profile's bypass_args.

    Ablation: query `project_hook_trust(project, profile)` with the base profile
    and the queried bypass_args are the bypass switch, so this fails."""
    _codex_validate_project(project, '[adapter]\nname = "codex"\npermission_mode = "sandboxed"\n')
    capsys.readouterr()
    base = get_profile("codex")
    sandboxed = base.for_permission_mode("sandboxed")
    assert sandboxed.bypass_args != base.bypass_args
    queried = []

    def trust(_path, profile):
        queried.append(profile.bypass_args)
        return codex_trust.TrustResult("trusted", "hook trust current")

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    cli.main(["validate", "--project", str(project.project), "--json"])
    finding = next(
        f for f in json.loads(capsys.readouterr().out)["findings"] if f["check"] == "hooks.trust"
    )
    assert finding["severity"] == "ok"
    # every role shares one sandboxed launch: one query, at the mode's args
    assert queried == [sandboxed.bypass_args]


@_SANDBOXED_ONLY_POSIX
def test_validate_fails_trust_untrusted_for_one_roles_permission_mode_launch(
    project, monkeypatch, capsys
):
    _codex_validate_project(
        project, '[adapter]\nname = "codex"\n[adapter.review]\npermission_mode = "sandboxed"\n'
    )
    capsys.readouterr()
    base = get_profile("codex")
    queried = []

    def trust(_path, profile):
        queried.append(profile.bypass_args)
        if profile.bypass_args == base.bypass_args:
            return codex_trust.TrustResult("trusted", "hook trust current")
        return codex_trust.TrustResult("untrusted", "hook trust stale under sandbox")

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    cli.main(["validate", "--project", str(project.project), "--json"])
    doc = json.loads(capsys.readouterr().out)
    findings = [f for f in doc["findings"] if f["check"] == "hooks.trust"]
    assert len(findings) == 1 and findings[0]["severity"] == "problem"
    message = findings[0]["message"]
    assert "hook trust stale under sandbox" in message and "review (sandboxed)" in message
    assert "dev (bypass)" not in message
    assert set(findings[0]["detail"]) >= {"profile", "project", "binary"}
    assert queried == [base.bypass_args, base.for_permission_mode("sandboxed").bypass_args]


def test_validate_does_not_run_project_owned_codex_profile(project, tmp_path, capsys):
    from bmad_loop.install import install_into

    install_bmad_config(project)
    install_into(project.project, clis=("codex",))
    capsys.readouterr()
    policy = project.project / ".bmad-loop/policy.toml"
    policy.write_text('[adapter]\nname = "codex"\n', encoding="utf-8")
    sentinel = tmp_path / "executed"
    binary = write_script_launcher(
        project.project,
        "codex-stub",
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('yes')\n",
    )
    overlay = project.project / ".bmad-loop/profiles/codex.toml"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(
        f'name = "codex"\nbinary = {json.dumps(str(binary))}\n'
        '[hooks]\ndialect = "codex-hooks-json"\nconfig_path = ".codex/hooks.json"\n'
        'events = { SessionStart = "SessionStart", Stop = "Stop" }\n',
        encoding="utf-8",
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert not sentinel.exists()
    finding = next(f for f in doc["findings"] if f["check"] == "hooks.trust")
    assert finding["severity"] == "problem" and "project-owned" in finding["message"]


@pytest.mark.parametrize("role", ["dev", "review", "triage"])
def test_validate_refuses_codex_stage_extra_args_that_change_hook_root(
    project, monkeypatch, capsys, role
):
    from bmad_loop.install import install_into

    install_bmad_config(project)
    install_into(project.project, clis=("codex",))
    capsys.readouterr()
    policy = project.project / ".bmad-loop/policy.toml"
    policy.write_text(
        f'[adapter]\nname = "codex"\n[adapter.{role}]\nextra_args = ["-C", "/another/project"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_a, **_kw: pytest.fail("a different launch root cannot certify hook trust"),
    )
    cli.main(["validate", "--project", str(project.project), "--json"])
    doc = json.loads(capsys.readouterr().out)
    trust = next(f for f in doc["findings"] if f["check"] == "hooks.trust")
    assert trust["severity"] == "problem"
    assert "adapter.extra_args" in trust["message"] and role in trust["message"]


def test_scan_and_live_probe_refuse_trust_at_their_own_directories(tmp_path, monkeypatch):
    profile = get_profile("codex")
    _config(tmp_path)
    calls = []

    def trust(path, _profile, *, binary=None, marker=None):
        calls.append((path, binary, marker))
        return codex_trust.TrustResult("untrusted", "hook trust stale")

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    scanned = probe.scan(
        cli="codex", profile=profile, project=tmp_path, hints=probe.Hints(binary="chosen")
    )
    assert scanned.hook_trust == "untrusted" and calls[-1][:2] == (tmp_path, "chosen")
    assert calls[-1][2] == "bmad-loop"

    class Mux:
        def available(self):
            return True

    class Launcher:
        def __init__(self, **_kwargs):
            pass

        def start(self, *_args):
            pytest.fail("untrusted probe hook config must stop before launch")

        def kill(self):
            pass

    monkeypatch.setattr(probe, "get_multiplexer", Mux)
    monkeypatch.setattr(probe, "_ProbeLauncher", Launcher)
    monkeypatch.setattr(probe.shutil, "which", lambda _binary, **_kwargs: "/bin/true")
    live = probe.probe(
        cli="codex", profile=profile, project=tmp_path, hints=probe.Hints(binary="chosen")
    )
    assert live.hook_trust == "untrusted"
    assert calls[-1][0] == probe.probe_workspace(profile)
    assert calls[-1][1:] == ("chosen", probe.PROBE_HOOK_NAME)
    assert "stable probe workspace" in live.warnings[0]


def test_trusted_live_probe_checks_stable_config_then_starts_zero_token_launcher(
    tmp_path, monkeypatch
):
    profile = get_profile("codex")
    events = []

    def trust(path, _profile, *, binary=None, marker=None):
        assert (path / profile.hooks.config_path).is_file()
        events.append(("trust", path, binary, marker))
        return codex_trust.TrustResult("trusted", "hook trust current")

    class Mux:
        def available(self):
            return True

    class Launcher:
        def __init__(self, **_kwargs):
            pass

        def start(self, argv, _env, cwd, _log_file):
            events.append(("start", cwd, argv[0]))
            return "fake-window"

        def kill(self):
            events.append(("kill",))

    class Watcher:
        def __init__(self, _capture_dir):
            pass

        def wait_for(self, *_args, **_kwargs):
            return object()  # scripted Stop; no model turn

    monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
    monkeypatch.setattr(probe, "get_multiplexer", Mux)
    monkeypatch.setattr(probe, "_ProbeLauncher", Launcher)
    monkeypatch.setattr(probe, "SignalWatcher", Watcher)
    monkeypatch.setattr(probe.shutil, "which", lambda _binary, **_kwargs: "/bin/true")
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    monkeypatch.setattr(probe, "discover_transcript", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(probe.time, "sleep", lambda _seconds: None)

    finding = probe.probe(
        cli="codex", profile=profile, project=tmp_path, hints=probe.Hints(binary="chosen")
    )
    assert finding.hook_trust == "trusted"
    assert events[0][0] == "trust" and events[0][1] == probe.probe_workspace(profile)
    assert events[0][2:] == ("chosen", probe.PROBE_HOOK_NAME)
    assert events[1] == ("start", events[0][1], "/bin/true")
    assert events[-1] == ("kill",)


class _LiveProbeHarness:
    """Fakes the mux, launcher, watcher and mkdtemp around ``probe.probe`` so a
    live probe runs with zero tokens and records where it queried trust, where
    it launched, and which ephemeral raw dirs it made."""

    def __init__(self, monkeypatch, trust_status: str = "untrusted"):
        self.trust_paths: list[Path] = []
        self.starts: list[Path] = []
        self.raw_dirs: list[Path] = []
        self.launch_envs: list[dict[str, str]] = []
        self.log_files: list[Path] = []
        harness = self
        real_mkdtemp = probe.tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            harness.raw_dirs.append(Path(path))
            return path

        def trust(path, _profile, *, binary=None, marker=None):
            harness.trust_paths.append(path)
            return codex_trust.TrustResult(trust_status, f"hook trust {trust_status}")

        class Mux:
            def available(self):
                return True

        class Launcher:
            def __init__(self, **_kwargs):
                pass

            def start(self, _argv, env, cwd, log_file):
                harness.starts.append(Path(cwd))
                harness.launch_envs.append(dict(env))
                harness.log_files.append(Path(log_file))
                return "fake-window"

            def kill(self):
                pass

        class Watcher:
            def __init__(self, _capture_dir):
                pass

            def wait_for(self, *_args, **_kwargs):
                return object()  # scripted Stop; no model turn

        monkeypatch.setattr(probe.tempfile, "mkdtemp", mkdtemp)
        monkeypatch.setattr(codex_trust, "project_hook_trust", trust)
        monkeypatch.setattr(probe, "get_multiplexer", Mux)
        monkeypatch.setattr(probe, "_ProbeLauncher", Launcher)
        monkeypatch.setattr(probe, "SignalWatcher", Watcher)
        monkeypatch.setattr(probe.shutil, "which", lambda _binary, **_kwargs: "/bin/true")
        monkeypatch.setattr(
            probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True)
        )
        monkeypatch.setattr(probe, "discover_transcript", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(probe.time, "sleep", lambda _seconds: None)

    def run(self, project: Path, cli_name: str = "codex") -> probe.ProfileFinding:
        return probe.probe(
            cli=cli_name,
            profile=get_profile(cli_name),
            project=project,
            hints=probe.Hints(binary="chosen"),
        )


def test_untrusted_live_probe_names_stable_workspace_and_keeps_only_hook_and_config(
    tmp_path, monkeypatch
):
    harness = _LiveProbeHarness(monkeypatch)
    profile = get_profile("codex")
    workspace = probe.probe_workspace(profile)
    assert workspace.parent == runs.state_root() / probe.PROBE_WORKSPACES_DIR

    finding = harness.run(tmp_path)

    assert finding.hook_trust == "untrusted" and harness.starts == []
    assert harness.trust_paths == [workspace]
    label = probe._workspace_label(workspace)
    step = finding.next_steps[-1]
    assert f"`{label}`" in step
    assert "Open Codex once in the stable probe workspace" in step
    assert "folder trust and hooks trust prompts" in step
    assert "bmad-loop probe-adapter codex --probe` from your project checkout" in step
    assert sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*")) == sorted(
        [
            probe.PROBE_HOOK_NAME,
            Path(profile.hooks.config_path).parent.as_posix(),
            Path(profile.hooks.config_path).as_posix(),
        ]
    )
    assert len(harness.raw_dirs) == 1 and not harness.raw_dirs[0].exists()
    raw = harness.raw_dirs[0]
    assert raw != workspace and workspace not in raw.parents and raw not in workspace.parents

    # the rendered report carries the workspace label past the egress guard
    report = probe.render_markdown(finding)
    assert label in report


def test_unverifiable_live_probe_gets_the_diagnostic_step_not_the_trust_step(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch, trust_status="unverifiable")

    finding = harness.run(tmp_path)

    assert finding.hook_trust == "unverifiable" and harness.starts == []
    assert finding.next_steps[-1] == (
        "Resolve the Codex hook trust diagnostic and re-run `bmad-loop probe-adapter codex --probe`"
    )
    assert not any("Open Codex once" in step for step in finding.next_steps)


def test_live_probe_workspace_reset_drops_strays_and_keeps_config_bytes(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch)
    profile = get_profile("codex")
    workspace = probe.probe_workspace(profile)
    config = workspace / profile.hooks.config_path

    harness.run(tmp_path)
    first = config.read_bytes()
    stray = workspace / "stray.txt"
    stray.write_text("left behind", encoding="utf-8")

    harness.run(tmp_path)

    assert not stray.exists()
    assert config.read_bytes() == first
    assert harness.trust_paths == [workspace, workspace]


def test_live_probe_workspace_reset_keeps_the_directory_an_operator_cd_into(tmp_path, monkeypatch):
    # The untrusted next step sends the operator to cd into the workspace; a
    # re-run from there must not unlink its own (and its shell's) cwd.
    harness = _LiveProbeHarness(monkeypatch)
    workspace = probe.probe_workspace(get_profile("codex"))
    harness.run(tmp_path)
    before = os.stat(workspace)
    (workspace / "stray-dir" / "nested").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours", encoding="utf-8")
    monkeypatch.chdir(workspace)
    if sys.platform != "win32":
        (workspace / "stray-link").symlink_to(outside, target_is_directory=True)

    harness.run(tmp_path)

    assert Path.cwd() == workspace  # cwd still resolves
    after = os.stat(workspace)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert not (workspace / "stray-dir").exists()
    assert not os.path.lexists(workspace / "stray-link")
    assert (outside / "keep.txt").is_file()  # the link was removed, not followed


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_live_probe_workspace_is_owner_only(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch)
    workspace = probe.probe_workspace(get_profile("codex"))
    workspace.mkdir(parents=True)
    workspace.chmod(0o775)  # an older run under a group-writable umask
    workspace.parent.chmod(0o775)

    harness.run(tmp_path)

    assert workspace.stat().st_mode & 0o777 == 0o700
    assert workspace.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_live_probe_refuses_a_linked_probe_workspaces_dir(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch, trust_status="trusted")
    workspace = probe.probe_workspace(get_profile("codex"))
    target = tmp_path / "elsewhere"
    (target / workspace.name).mkdir(parents=True)
    keep = target / workspace.name / "keep.txt"
    keep.write_text("not ours", encoding="utf-8")
    workspace.parent.parent.mkdir(parents=True, exist_ok=True)
    workspace.parent.symlink_to(target, target_is_directory=True)

    finding = harness.run(tmp_path)

    assert finding.hook_trust == "unverifiable" and harness.starts == []
    assert "symlink or junction" in finding.warnings[-1]
    assert keep.is_file()


def test_trusted_live_probe_launches_in_stable_workspace_and_removes_raw_dir(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch, trust_status="trusted")
    workspace = probe.probe_workspace(get_profile("codex"))

    finding = harness.run(tmp_path)

    assert finding.hook_trust == "trusted"
    assert harness.starts == [workspace]
    assert len(harness.raw_dirs) == 1 and not harness.raw_dirs[0].exists()
    raw = harness.raw_dirs[0]
    # captures and the launch log stay in the ephemeral raw dir, never the workspace
    assert harness.log_files == [raw / "probe.log"]
    assert harness.launch_envs[0]["BMAD_LOOP_PROBE_CAPTURE_DIR"] == str(raw / "capture")
    assert harness.launch_envs[0]["BMAD_LOOP_RUN_DIR"] == str(raw)
    assert (workspace / probe.PROBE_HOOK_NAME).is_file()


@pytest.mark.parametrize("fault", ["state-root", "reset"])
def test_live_probe_workspace_fault_is_unverifiable_without_launch(tmp_path, monkeypatch, fault):
    harness = _LiveProbeHarness(monkeypatch, trust_status="trusted")
    if fault == "state-root":

        def no_root():
            raise runs.StateRootError("cannot locate a state directory")

        monkeypatch.setattr(probe.runs, "state_root", no_root)
    else:
        # a plain file where the workspace dir belongs: mkdir refuses it
        workspace = probe.probe_workspace(get_profile("codex"))
        workspace.parent.mkdir(parents=True)
        workspace.write_text("not a dir", encoding="utf-8")

    finding = harness.run(tmp_path)

    assert finding.hook_trust == "unverifiable"
    assert harness.trust_paths == [] and harness.starts == []
    assert "could not prepare the stable probe workspace" in finding.warnings[-1]
    step = finding.next_steps[-1]
    assert "re-run `bmad-loop probe-adapter codex --probe`" in step
    if fault == "state-root":
        assert "BMAD_LOOP_STATE_DIR" in step and "Close any Codex session" not in step
    else:
        assert "Close any Codex session running in the probe workspace" in step
        assert "check its parent directory is writable" in step
        assert "BMAD_LOOP_STATE_DIR" not in step
        assert f"`{probe._workspace_label(probe.probe_workspace(get_profile('codex')))}`" in step
    assert len(harness.raw_dirs) == 1 and not harness.raw_dirs[0].exists()
    probe.render_markdown(finding)  # passes the egress guard


def test_non_codex_live_probe_keeps_the_ephemeral_workspace(tmp_path, monkeypatch):
    harness = _LiveProbeHarness(monkeypatch)

    finding = harness.run(tmp_path, cli_name="claude")

    assert finding.hook_trust is None
    assert harness.trust_paths == []
    assert harness.starts == harness.raw_dirs and len(harness.raw_dirs) == 1
    assert not harness.raw_dirs[0].exists()
    assert not (runs.state_root() / probe.PROBE_WORKSPACES_DIR).exists()


def _digest(name: str) -> str:
    return "-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("codex", "codex"),
        ("my codex/2", "my_codex_2" + _digest("my codex/2")),
        ("..", "profile" + _digest("..")),
        ("", "profile" + _digest("")),
        ("nul", "_nul" + _digest("nul")),
        ("CON.x", "_CON.x" + _digest("CON.x")),
        ("codex.", "codex" + _digest("codex.")),
    ],
)
def test_probe_workspace_name_is_path_safe(name, expected):
    profile = replace(get_profile("codex"), name=name)
    assert probe.probe_workspace(profile) == (
        runs.state_root() / probe.PROBE_WORKSPACES_DIR / expected
    )


def test_probe_workspace_names_that_coerce_alike_stay_distinct():
    base = get_profile("codex")
    names = ["my codex/2", "my_codex_2", "my:codex:2"]
    workspaces = {probe.probe_workspace(replace(base, name=n)) for n in names}
    assert len(workspaces) == len(names)


def test_workspace_label_redacts_an_email_shaped_component_without_the_username():
    # Off the username branch (a tmp state root embeds the user): only the
    # egress-guard fallback can catch the email here.
    path = Path("/mnt/accounts/bob@example.net/state") / probe.PROBE_WORKSPACES_DIR / "codex"
    assert not sanitize.embeds_current_username(str(path))
    label = probe._workspace_label(path)
    assert "bob@example.net" not in label and sanitize.assert_no_leak(label) == []
    assert label.endswith(f"{probe.PROBE_WORKSPACES_DIR}/codex")


def test_workspace_label_redacts_an_email_shaped_state_root(tmp_path, monkeypatch):
    monkeypatch.setenv(envvars.STATE_DIR, str(tmp_path / "bob@example.net" / "state"))
    harness = _LiveProbeHarness(monkeypatch)
    label = probe._workspace_label(probe.probe_workspace(get_profile("codex")))
    assert "bob@example.net" not in label and sanitize.assert_no_leak(label) == []

    finding = harness.run(tmp_path)

    assert f"`{label}`" in finding.next_steps[-1]
    probe.render_markdown(finding)  # passes the egress guard


def test_probe_json_exits_nonzero_and_names_hook_trust(tmp_path, monkeypatch, capsys):
    _config(tmp_path)
    monkeypatch.setattr(
        codex_trust,
        "project_hook_trust",
        lambda *_args, **_kwargs: codex_trust.TrustResult("untrusted", "hook trust stale"),
    )
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    monkeypatch.setattr(probe, "discover_transcript", lambda *_args, **_kwargs: None)
    rc = cli.main(
        ["probe-adapter", "codex", "--project", str(tmp_path), "--binary", "chosen", "--json"]
    )
    out, err = capsys.readouterr()
    assert rc == 1 and "FAIL" in err
    doc = json.loads(out)
    assert doc["hook_trust"] == "untrusted"
    assert "hook trust stale" in doc["warnings"][0]


def test_probe_scan_with_unregistered_codex_hooks_is_non_green(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(probe, "run_version_help", lambda binary: probe.FlagFinding(binary, True))
    monkeypatch.setattr(probe, "discover_transcript", lambda *_args, **_kwargs: None)
    rc = cli.main(["probe-adapter", "codex", "--project", str(tmp_path), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert doc["hooks_registered"] is False
    assert doc["hook_trust"] != "trusted"
    assert any("hook trust" in warning for warning in doc["warnings"])


def test_probe_codex_with_invalid_profile_cannot_fall_back_to_green_scan(tmp_path, capsys):
    overlay = tmp_path / ".bmad-loop/profiles/codex.toml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("invalid = [", encoding="utf-8")
    rc = cli.main(
        ["probe-adapter", "codex", "--project", str(tmp_path), "--binary", "chosen", "--json"]
    )
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert rc == 1 and "FAIL" in err
    assert doc["hook_trust"] == "unverifiable"
    assert any("hook trust unverifiable" in warning for warning in doc["warnings"])


def test_continuous_unrelated_messages_cannot_extend_rpc_deadline(tmp_path, monkeypatch):
    script = write_script_launcher(
        tmp_path,
        "chatty-codex",
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    message = json.loads(line)\n"
        "    if message.get('method') == 'initialize':\n"
        "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
        "    if message.get('method') == 'hooks/list':\n"
        "        deadline = time.monotonic() + 1\n"
        "        while time.monotonic() < deadline:\n"
        "            print(json.dumps({'method': 'unrelated'}), flush=True)\n",
    )
    monkeypatch.setattr(codex_trust, "_TIMEOUT_S", 0.1)
    with pytest.raises(TimeoutError):
        codex_trust._hooks_list(str(script), tmp_path, {})


def test_trust_accepts_no_daemon_launch_arg(tmp_path, monkeypatch):
    """The shipped profile launches with `--no-daemon`, which changes where the
    app-server is hosted, not which hooks are discovered: it resolves trusted,
    not unverifiable. Ablation target: drop NO_DAEMON_ARG from the safe set."""
    data = _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, data))
    profile = get_profile("codex")
    assert profile.launch_args == (codex_trust.NO_DAEMON_ARG,)
    assert codex_trust.project_hook_trust(tmp_path, profile).status == "trusted"


def test_trust_still_refuses_unknown_launch_args(tmp_path, monkeypatch):
    data = _config(tmp_path)
    monkeypatch.setattr(codex_trust, "resolved_codex_binary", lambda *_: "codex-stub")
    monkeypatch.setattr(codex_trust, "_hooks_list", lambda *_: _rpc(tmp_path, data))
    profile = replace(
        get_profile("codex"), launch_args=(codex_trust.NO_DAEMON_ARG, "--profile", "x")
    )
    result = codex_trust.project_hook_trust(tmp_path, profile)
    assert result.status == "unverifiable"
    assert "launch arguments" in result.reason


def test_hook_discovery_args_safe_accepts_no_daemon():
    assert codex_trust.hook_discovery_args_safe(None)
    assert codex_trust.hook_discovery_args_safe(("--no-daemon",))
    assert codex_trust.hook_discovery_args_safe(
        ("--no-daemon", "--dangerously-bypass-approvals-and-sandbox")
    )
    assert not codex_trust.hook_discovery_args_safe(("--no-daemon", "-c", "x=1"))


def test_hook_discovery_args_safe_shipped_sandboxed_mapping_is_safe():
    from bmad_loop.adapters.profile import get_profile

    sandboxed = get_profile("codex").for_permission_mode("sandboxed", platform="linux")
    assert codex_trust.hook_discovery_args_safe(sandboxed.bypass_args)


@pytest.mark.parametrize(
    "args",
    [
        ("--sandbox", "workspace-write"),
        ("--ask-for-approval", "never"),
        ("--sandbox", "workspace-write", "--ask-for-approval", "never", "--no-daemon"),
        ("-c", 'default_permissions="bmad_loop"'),
        ("-c", 'permissions.bmad_loop.extends=":workspace"'),
    ],
)
def test_hook_discovery_args_safe_accepts_safe_pairs(args):
    assert codex_trust.hook_discovery_args_safe(args)


@pytest.mark.parametrize(
    "args",
    [
        # a pair value standing alone, or a pair flag with no value
        ("never",),
        ("workspace-write",),
        ("--ask-for-approval",),
        ("--no-daemon", "--sandbox"),
        # a known flag with an unlisted value
        ("--sandbox", "danger-full-access"),
        ("--ask-for-approval", "on-request"),
        # a config override outside the permission-profile keys
        ("-c", "hooks.x=1"),
        ("-c", "default_permissions_extra=1"),
        # an unknown flag consuming a safe token as its value
        ("--profile", "never"),
    ],
)
def test_hook_discovery_args_safe_refuses_unknown_or_split_pairs(args):
    assert not codex_trust.hook_discovery_args_safe(args)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("codex-cli 0.164.0", (0, 164, 0)),
        ("0.156.0", (0, 156, 0)),
        ("codex-cli 0.155.1-alpha.2", (0, 155, 1)),
        ("codex-cli", None),
        ("", None),
    ],
)
def test_parse_codex_version(text, expected):
    assert codex_trust.parse_codex_version(text) == expected
