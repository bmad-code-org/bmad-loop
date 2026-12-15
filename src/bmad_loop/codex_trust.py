"""Read Codex's own hook trust verdict without starting a model turn.

The private trust hash belongs to Codex.  This module asks its read-only
``hooks/list`` app-server method and joins that answer to the exact commands in
the hook config at the directory an operation will use, or, in a linked git
worktree, at the main checkout Codex maps that directory to
(:func:`worktree_hook_root`).
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .adapters.profile import CLIProfile, ProfileError
from .install import _hook_command, _relay_command
from .process_host import ProcessHostError, get_process_host
from .verify import GitError, git_common_dir, git_toplevel

_EVENTS = {"SessionStart": "sessionStart", "Stop": "stop"}
_RELAY_MARKER = "bmad-loop"
_PROBE_MARKER = "bmad_loop_probe_hook.py"
_TIMEOUT_S = 5.0
# Runs the client with an in-process app-server instead of a shared background
# daemon, so tools and hooks inherit the session window's BMAD_LOOP_* env.
NO_DAEMON_ARG = "--no-daemon"
# The first Codex that accepts NO_DAEMON_ARG; older ones exit at launch on it.
CODEX_MIN_VERSION: tuple[int, int, int] = (0, 156, 0)
# Why a Codex session can report no hook events: the sweep's failure text and
# the adapter's session-start-missing journal notice both carry it.
DAEMON_ENV_HINT = (
    "a Codex session attached to a shared app-server daemon runs tools and hooks"
    f" without the BMAD_LOOP_* environment; keep {NO_DAEMON_ARG} in the profile's"
    f" launch_args (Codex >= {CODEX_MIN_VERSION[0]}.{CODEX_MIN_VERSION[1]})"
)
# Launch args that leave hook discovery unchanged: the bypass switch changes
# approvals, and NO_DAEMON_ARG changes where the app-server is hosted.
_HOOK_DISCOVERY_SAFE_ARGS = frozenset({"--dangerously-bypass-approvals-and-sandbox", NO_DAEMON_ARG})
# Flag/value pairs that leave it unchanged too: they pick the sandbox and the
# approval policy (`adapter.permission_mode = "sandboxed"`, #727). A pair is safe
# only as a whole, so its value alone (`never`) or an unlisted value is not.
_HOOK_DISCOVERY_SAFE_PAIRS: dict[str, frozenset[str]] = {
    "--sandbox": frozenset({"workspace-write"}),
    "--ask-for-approval": frozenset({"never"}),
}
# `-c key=value` overrides whose key only defines or selects a permission
# profile (the shipped codex sandboxed mapping); any other key may move config
# or hook discovery.
_CONFIG_FLAG = "-c"
_SAFE_CONFIG_KEY_RE = re.compile(r"(?:default_permissions|permissions\.[A-Za-z0-9_.-]+)\s*=")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# The ``unverifiable`` reason when the ``hooks/list`` query itself failed (spawn
# error, timeout, protocol breakage) rather than Codex returning a verdict.
# Exported so callers can tell a transient query failure from a real answer.
QUERY_FAILED_REASON = "hook trust could not be queried from Codex"


@dataclass(frozen=True)
class TrustResult:
    status: str  # trusted | untrusted | unverifiable
    reason: str
    # The fault reading the git layout (worktree hook mapping) during this query,
    # whatever the verdict: a caller explaining the verdict reuses it instead of
    # probing git again, which after a hang would re-pay the whole timeout.
    layout_fault: str | None = None
    # The main checkout whose hooks and hook trust Codex applies to the queried
    # linked worktree (:func:`worktree_hook_root`, at the worktree's offset), or
    # None when Codex reads the queried directory's own: a caller naming where to
    # accept trust, or redacting that path from the reason, needs no git probe.
    main_checkout: Path | None = None


def parse_codex_version(text: str) -> tuple[int, int, int] | None:
    """The first ``X.Y.Z`` in ``codex --version`` output, or None when there is
    none. Codex prints ``codex-cli 0.164.0``."""
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    major, minor, patch = (int(group) for group in match.groups())
    return major, minor, patch


def hook_discovery_args_safe(args: tuple[str, ...] | None) -> bool:
    """Whether extra launch args can leave hook discovery unchanged.

    Every token must be a safe single arg or part of a safe flag/value pair
    (``--ask-for-approval never``, ``-c default_permissions=...``); anything else,
    a dangling flag or a pair value standing alone, is unverifiable."""
    if args is None:
        return True
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _HOOK_DISCOVERY_SAFE_ARGS:
            i += 1
            continue
        if i + 1 >= len(args):
            return False
        value = args[i + 1]
        if arg in _HOOK_DISCOVERY_SAFE_PAIRS:
            if value not in _HOOK_DISCOVERY_SAFE_PAIRS[arg]:
                return False
        elif arg != _CONFIG_FLAG or not _SAFE_CONFIG_KEY_RE.match(value):
            return False
        i += 2
    return True


def resolved_codex_binary(binary: str, env: dict[str, str]) -> str | None:
    """Resolve with the same PATH used by the trust query and session launch."""
    return shutil.which(binary, path={**os.environ, **env}.get("PATH"))


def _commands(
    config: object, profile: CLIProfile, project: Path, marker: str
) -> dict[str, list[str]] | None:
    if not isinstance(config, dict) or not isinstance(config.get("hooks"), dict):
        raise ValueError("malformed Codex hook config")
    events = profile.hooks.events
    if not all(events.get(event) == event for event in _EVENTS):
        return None
    found: dict[str, list[str]] = {}
    for canonical in _EVENTS:
        if marker == _RELAY_MARKER:
            expected_command = _hook_command(project, profile, canonical)
        else:
            host = get_process_host()
            expected_command = (
                f"{host.hook_interpreter()} {host.shell_quote(str(project / marker))} {canonical}"
            )
        handlers = config["hooks"].get(canonical)
        if handlers is None:
            return None
        if not isinstance(handlers, list):
            raise ValueError("malformed Codex hook handlers")
        commands: list[str] = []
        for group in handlers:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError("malformed Codex hook group")
            for hook in group["hooks"]:
                if not isinstance(hook, dict):
                    raise ValueError("malformed Codex hook entry")
                command = hook.get("command")
                if not isinstance(command, str):
                    continue
                is_relay = _relay_command(command) if marker == _RELAY_MARKER else marker in command
                if is_relay:
                    # A SessionStart matcher can exclude startup even when
                    # Codex reports the command trusted and enabled. The
                    # installed relay has none; refuse customized matchers.
                    if canonical == "SessionStart" and group.get("matcher") not in (None, ""):
                        return None
                    if command != expected_command:
                        return None
                    commands.append(command)
        if not commands:
            return None
        found[canonical] = commands
    return found


def _hooks_list(binary: str, cwd: Path, env: dict[str, str]) -> object:
    """Execute initialize → initialized → hooks/list with one absolute deadline."""
    child = subprocess.Popen(
        [binary, "app-server", "--stdio"],
        cwd=cwd,
        env={**os.environ, **env},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    stdin, stdout = child.stdin, child.stdout
    assert stdin is not None and stdout is not None
    lines: queue.Queue[str] = queue.Queue()

    def read_lines() -> None:
        for line in stdout:
            lines.put(line)
        lines.put("")

    threading.Thread(target=read_lines, daemon=True).start()
    deadline = time.monotonic() + _TIMEOUT_S

    def send(message: dict) -> None:
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()

    def response(identifier: int) -> object:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex hooks/list timed out")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("Codex hooks/list timed out") from exc
            if not line:
                raise ValueError("Codex app server closed before hooks/list")
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError("Codex app server returned invalid JSON") from exc
            if not isinstance(message, dict) or message.get("id") != identifier:
                continue  # notifications and unrelated messages
            if "error" in message:
                raise ValueError("Codex app server refused hooks/list")
            if "result" not in message:
                raise ValueError("Codex app server omitted a result")
            return message["result"]

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "bmad-loop", "version": "0"},
                    "capabilities": {"experimentalApi": True},
                },
            }
        )
        response(1)
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "hooks/list",
                "params": {"cwds": [str(cwd.resolve())]},
            }
        )
        return response(2)
    finally:
        if child.poll() is None:
            if os.name == "nt":
                # An npm .cmd shim is a cmd.exe parent. Kill its tree before
                # the wrapper exits and leaves the app server running.
                try:
                    get_process_host().force_kill(child.pid)
                except (OSError, ProcessHostError):
                    child.kill()
            else:
                child.kill()
        child.wait(timeout=2)


def _path_key(p: str) -> str:
    """A path as Codex's ``sourcePath`` and ours compare: separators and, on Windows, case folded."""
    return os.path.normcase(os.path.normpath(p))


def _worktree_hook_mapping(project: Path) -> tuple[Path, Path] | None:
    """`(root Codex reads project hooks from, git toplevel of project)`, or None.

    The one implementation of Codex's rule, documented on :func:`worktree_hook_root`.
    A git fault raises :class:`GitError`."""
    top = git_toplevel(project)  # None outside a repository: not a fault
    if top is None:
        return None
    common = git_common_dir(project)
    if common.name != ".git":
        return None
    return common.parent, top


def worktree_hook_root(project: Path) -> Path | None:
    """The checkout whose ``.codex/`` hooks (and hook trust) Codex applies to `project`.

    Codex (>= 0.131, openai/codex#21969) resolves a linked worktree to the main
    checkout for project hooks: when ``git rev-parse --git-common-dir`` is a
    directory named exactly ``.git`` (resolved path), it reads hooks from that
    directory's parent at the same offset below the toplevel, and ignores the
    worktree's own copy. If the mapped file is missing, Codex lists no hooks and
    reports no warning or error. Probed against Codex 0.175 ``hooks/list``:

    ============================================  ===============================
    layout (common dir)                           Codex reads hooks from
    ============================================  ===============================
    main checkout (``P/.git``)                    ``P`` (itself)
    linked worktree of ``P`` (``P/.git``)         ``P``
    worktree of a bare repo named ``P/.git``      ``P``
    worktree of a bare ``repo.git``               the worktree itself
    worktree of a ``--separate-git-dir`` repo     the worktree itself
    submodule worktree (``SP/.git/modules/S``)    the worktree itself
    ============================================  ===============================

    Returns that root, or None when Codex reads the worktree's own file (the last
    three rows) or `project` lies in no repository. A plain main checkout maps to
    itself. A git fault raises :class:`GitError`."""
    mapping = _worktree_hook_mapping(project)
    return None if mapping is None else mapping[0]


def _hook_source_paths(
    project: Path, config_path: Path
) -> tuple[frozenset[str], Path | None, Path | None, str | None]:
    """`(path keys Codex may report for the hook config, the mapped config path or
    None, the main checkout Codex maps `project` to or None, git fault or None)`.

    The worktree's own config path is always accepted; the path Codex maps it to
    (:func:`worktree_hook_root`, same offset below the toplevel) is added. The
    main checkout is None unless it differs from `project` (a linked worktree). A
    git fault leaves only the worktree path (fail-closed) and is returned so the
    caller can say git could not be read."""
    paths = {_path_key(str(config_path))}
    try:
        mapping = _worktree_hook_mapping(project)
        if mapping is None:
            return frozenset(paths), None, None, None
        root, top = mapping
        mapped = root / config_path.relative_to(top)
        checkout = root / project.resolve().relative_to(top)
    except (GitError, OSError, RuntimeError, ValueError) as e:
        # OSError/RuntimeError: resolving the common dir git reported (a symlink
        # loop raises RuntimeError on 3.11/3.12) — a layout fault, not a crash
        return frozenset(paths), None, None, str(e) or type(e).__name__
    paths.add(_path_key(str(mapped)))
    own = _path_key(str(checkout)) == _path_key(str(project.resolve()))
    return frozenset(paths), mapped, None if own else checkout, None


def _mapped_config_fault(mapped: Path) -> TrustResult | None:
    """The verdict when Codex listed no relay and its mapped hook file is not usable.

    A confirmed absence (or a non-file) is ``untrusted``: Codex lists no hooks for
    a missing mapped file and reports nothing. A stat that fails otherwise
    (permission, I/O) is ``unverifiable`` and names the error, rather than escape
    the trust oracle (``Path.is_file`` re-raises those before Python 3.14)."""
    try:
        present = stat.S_ISREG(mapped.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        present = False
    except OSError as e:
        return TrustResult(
            "unverifiable", f"hook trust could not read {mapped} ({type(e).__name__})"
        )
    if present:
        return None
    return TrustResult(
        "untrusted",
        f"hook trust: Codex reads this linked worktree's hooks from {mapped},"
        " which does not exist; run `bmad-loop init --cli codex` in the main"
        " checkout",
    )


def _alternate_config_fault(
    path: Path, profile: CLIProfile, project: Path, marker: str, expected: dict[str, list[str]]
) -> TrustResult | None:
    """None when the hook file Codex loaded instead of the worktree's passes the
    same checks; otherwise the verdict. Content that differs, or a file confirmed
    absent, is ``untrusted``; a file that cannot be read otherwise is
    ``unverifiable`` and names the error, so a read fault is not reported as a
    content mismatch."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError:
        text = None
    except (FileNotFoundError, NotADirectoryError):
        return TrustResult(
            "untrusted",
            f"hook trust: the main-checkout hook file {path} does not exist; run"
            " `bmad-loop init --cli codex` in the main checkout",
        )
    except OSError as e:
        return TrustResult(
            "unverifiable",
            f"hook trust could not read the main-checkout hook file {path} ({type(e).__name__})",
        )
    try:
        usable = (
            text is not None and _commands(json.loads(text), profile, project, marker) == expected
        )
    except (ValueError, ProfileError):
        usable = False
    if usable:
        return None
    return TrustResult("untrusted", f"hook trust: the main-checkout hook file {path} differs")


def project_hook_trust(
    project: Path,
    profile: CLIProfile,
    *,
    binary: str | None = None,
    marker: str = _RELAY_MARKER,
) -> TrustResult:
    """Fail closed unless Codex reports every required configured hook trusted."""
    if profile.hooks.dialect != "codex-hooks-json":
        return TrustResult("unverifiable", "hook trust applies only to Codex hooks")
    # The bypass switch and the sandboxed mode's sandbox/approval/permission-profile
    # args change approvals, and --no-daemon changes where the app-server is
    # hosted; none changes which config or hooks are discovered, and the
    # `_hooks_list` oracle already runs its own `app-server --stdio`. Other launch
    # arguments can select a different config and cannot be mirrored here.
    if not hook_discovery_args_safe(profile.launch_args) or not hook_discovery_args_safe(
        profile.bypass_args
    ):
        return TrustResult("unverifiable", "hook trust cannot verify profile launch arguments")
    config_path = (project / profile.hooks.config_path).resolve()
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return TrustResult("unverifiable", "hook trust config is unreadable")
    try:
        commands = _commands(config, profile, project, marker)
    except ProfileError as e:
        return TrustResult("unverifiable", f"hook trust installed relay unavailable: {e}")
    except ValueError:
        return TrustResult("unverifiable", "hook trust config has malformed fields")
    if commands is None:
        return TrustResult(
            "untrusted", "hook trust: a required SessionStart or Stop relay is not usable"
        )
    # Windows npm installs expose a codex.cmd shim through PATHEXT. Popen with
    # a bare name need not find it; which() returns the executable run would use.
    resolved_binary = resolved_codex_binary(binary or profile.binary, profile.env)
    if resolved_binary is None:
        return TrustResult("unverifiable", "hook trust Codex binary is unavailable")
    try:
        result = _hooks_list(resolved_binary, project, profile.env)
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
        return TrustResult("unverifiable", QUERY_FAILED_REASON)
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return TrustResult("unverifiable", "hook trust response has an unfamiliar shape")
    entries = result["data"]
    if len(entries) != 1 or not isinstance(entries[0], dict):
        return TrustResult("unverifiable", "hook trust response has an unfamiliar directory")
    entry = entries[0]
    if entry.get("cwd") != str(project.resolve()):
        return TrustResult("unverifiable", "hook trust response names another directory")
    if (
        not isinstance(entry.get("errors"), list)
        or not isinstance(entry.get("hooks"), list)
        or not isinstance(entry.get("warnings"), list)
    ):
        return TrustResult("unverifiable", "hook trust response has malformed fields")
    if entry["errors"] or entry["warnings"]:
        return TrustResult("unverifiable", "hook trust discovery reported errors or warnings")
    hooks = entry["hooks"]
    # Codex trusting the relays in the queried directory's own hook file settles
    # the verdict whatever the git layout: the layout only admits the mapped file
    # of a linked worktree, which Codex reads instead of, never beside, its own.
    # Reading the layout only when that does not settle it keeps a git fault from
    # costing its timeout and then vanishing behind a trusted verdict.
    own_only = frozenset({_path_key(str(config_path))})
    verdict = _hook_verdict(
        hooks, commands, profile, project, marker, config_path, own_only, None, None
    )
    if verdict.status == "trusted":
        return verdict
    source_paths, mapped, checkout, git_fault = _hook_source_paths(project, config_path)
    verdict = _hook_verdict(
        hooks, commands, profile, project, marker, config_path, source_paths, mapped, git_fault
    )
    return replace(verdict, layout_fault=git_fault, main_checkout=checkout)


def _hook_verdict(
    hooks: list,
    commands: dict[str, list[str]],
    profile: CLIProfile,
    project: Path,
    marker: str,
    config_path: Path,
    source_paths: frozenset[str],
    mapped: Path | None,
    git_fault: str | None,
) -> TrustResult:
    """The verdict on Codex's listed `hooks` for the required relay `commands`."""
    config_key = _path_key(str(config_path))
    for hook in hooks:
        if (
            not isinstance(hook, dict)
            or not all(
                isinstance(hook.get(key), str) for key in ("sourcePath", "eventName", "trustStatus")
            )
            or not isinstance(hook.get("enabled"), bool)
        ):
            return TrustResult("unverifiable", "hook trust response contains a malformed hook")
    for canonical, expected in commands.items():
        matches: list[dict] = []
        for hook in hooks:
            if (
                _path_key(hook["sourcePath"]) not in source_paths
                or hook.get("eventName") != _EVENTS[canonical]
            ):
                continue
            if hook.get("handlerType") != "command" or not isinstance(hook.get("command"), str):
                return TrustResult(
                    "unverifiable", "hook trust response has unfamiliar handler fields"
                )
            # Past the source-path gate, a path other than the worktree's own is
            # the mapped file. Read and name it by our spelling, not Codex's
            # equivalent one (Windows: other separators or drive case), so the
            # reason carries a path the probe's redaction recognizes.
            if mapped is not None and _path_key(hook["sourcePath"]) != config_key:
                fault = _alternate_config_fault(mapped, profile, project, marker, commands)
                if fault is not None:
                    return fault
            matches.append(hook)
        for command in expected:
            candidates = [h for h in matches if h["command"] == command]
            if len(candidates) != 1:
                if git_fault is not None:
                    return TrustResult(
                        "unverifiable", f"hook trust could not read the git layout: {git_fault}"
                    )
                if mapped is not None and _path_key(str(mapped)) != config_key:
                    fault = _mapped_config_fault(mapped)
                    if fault is not None:
                        return fault
                return TrustResult("untrusted", f"hook trust: Codex omitted the {canonical} relay")
            hook = candidates[0]
            status = hook.get("trustStatus")
            if not isinstance(status, str) or not isinstance(hook.get("enabled"), bool):
                return TrustResult("unverifiable", "hook trust response has malformed trust fields")
            if status not in {"trusted", "managed", "modified", "untrusted"}:
                return TrustResult("unverifiable", "hook trust response has unfamiliar status")
            if status not in {"trusted", "managed"} or not hook["enabled"]:
                return TrustResult(
                    "untrusted", f"hook trust is stale for {canonical}; accept hooks in Codex"
                )
    return TrustResult("trusted", "Codex hook trust current for SessionStart and Stop")
