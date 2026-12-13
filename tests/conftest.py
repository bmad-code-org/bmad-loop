"""Shared fixtures: a sandbox BMAD project with a real git repo, and helpers
that simulate the side effects skill sessions would have on disk."""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import perf_report
import pytest
import yaml

from bmad_loop import (
    cli,
    documents,
    envvars,
    install,
    integrationlock,
    platform_util,
    runs,
    skill_locate,
    ticketlayout,
    ticketmodel,
    win32_at,
)
from bmad_loop.adapters.base import SessionResult, SessionSpec
from bmad_loop.bmadconfig import ProjectPaths, load_paths
from bmad_loop.checks import ValidationReport
from bmad_loop.journal import STATE_FILE, Journal, save_state
from bmad_loop.model import PAUSE_ESCALATION, Phase, RunState, SessionRecord, StoryTask
from bmad_loop.plugins.grants import GrantSet
from bmad_loop.statemachine import PlanTransitionRefused, check_plan_transition
from bmad_loop.ticketmodel import (
    Capability,
    EpicRow,
    FindResult,
    NextView,
    StatusView,
    TicketRow,
)
from bmad_loop.tickettree import (
    PlanMark,
    TicketsNoMatch,
    TicketsPinMismatch,
    TicketsPlanMismatch,
    TicketsTransitionRefused,
)
from bmad_loop.verify import finalize_commit, rev_parse_head

# The suite reads/writes UTF-8 files (specs, journals, JSON, reports). Windows'
# default text encoding is cp1252, so a plain read_text()/open() throws
# UnicodeDecodeError on any non-ASCII byte — a whole class of "passes on Linux,
# dies on Windows" failures. Require UTF-8 mode on win32 so local runs match CI
# (whose windows job sets PYTHONUTF8=1) instead of failing with cryptic charmap
# errors deep in an unrelated test.
if sys.platform == "win32" and not sys.flags.utf8_mode:
    raise pytest.UsageError(
        "Windows test runs must use UTF-8 mode: set PYTHONUTF8=1 or pass -X utf8 "
        "(e.g. `set PYTHONUTF8=1 && uv run pytest`). The suite assumes UTF-8 to "
        "match the files under test; CI's windows job sets this automatically."
    )

# Modules that bind `get_multiplexer` by name at import. Tests swap a stand-in in
# by patching `multiplexer.get_multiplexer`, and monkeypatch restores only that
# module: one of these first imported while a patch stood (cli imports
# `tui.launch` lazily) keeps the stand-in for every later test on the worker.
# Importing them here binds the real function before any test runs (DW-566).
# `tests/test_conftest.py` holds this list to the module-level binders in src.
_MUX_BINDING_MODULES = (
    "bmad_loop.adapters.generic",
    "bmad_loop.probe",
    "bmad_loop.runs",
    "bmad_loop.tui.app",
    "bmad_loop.tui.launch",
)
for _mod in _MUX_BINDING_MODULES:
    # tui.app needs the `tui` extra; without textual it cannot be imported at all,
    # so it cannot capture a stand-in either.
    if _mod != "bmad_loop.tui.app" or importlib.util.find_spec("textual") is not None:
        importlib.import_module(_mod)


# Opt-in runtime metrics (`--test-metrics-dir=PATH`, tests/perf_report.py). Both
# hooks only register the options and, when the directory option is given, the
# recorder; without it nothing else of that module runs.
def pytest_addoption(parser: pytest.Parser) -> None:
    perf_report.add_options(parser)


def pytest_configure(config: pytest.Config) -> None:
    perf_report.configure(config)


def _codec_rejects_bad_byte() -> bool:
    """Whether byte 0xff is undecodable in the codec ``text=True`` will use.

    Probes ``TextIOWrapper`` with ``encoding=None`` rather than naming a codec,
    because that is the very default ``subprocess``'s text mode resolves for the
    child's streams — asking the machinery beats predicting it from the locale.
    """
    try:
        io.TextIOWrapper(io.BytesIO(b"\xff")).read()
    except UnicodeDecodeError:
        return True
    return False


# Guard for every test whose subject is a STRICT DECODE of subprocess output.
# Byte 0xff is undecodable only in UTF-8/ASCII; every ISO-8859-x and cp125x codec
# maps all 256 byte values, so under such a locale the strict decode never raises
# and those tests pass *with the bug restored* — a silent vacuity rather than a
# failure (verified: under LC_ALL=et_EE.iso885915 the #378 ablation passes). No
# single byte is undecodable everywhere, so this skips instead, leaving each test
# either exercising the fault or saying plainly that it did not. CI is always on
# the exercising side: the Linux legs run UTF-8 and the Windows legs set
# PYTHONUTF8=1 (.github/workflows/ci.yml).
#
# Shared here because three test modules need it; test_verify.py predates that and
# still carries its own local copy.
needs_strict_codec = pytest.mark.skipif(
    not _codec_rejects_bad_byte(),
    reason="host codec decodes 0xff (e.g. an ISO-8859-x locale), so nothing here "
    "would exercise the strict decode this fix is about",
)


# The single xdist scheduling group every real-multiplexer E2E joins. Spelled once
# here so the two E2E modules and the guard in tests/test_conftest.py read the same
# constant; a second spelling is a group that silently does not collide with this one.
REAL_MUX_XDIST_GROUP = "real_mux_e2e"

# Pin every test that spawns a REAL tmux server onto one xdist worker (DW-95). These
# E2Es are the suite's only wall-clock-sensitive tests: each waits on a live session
# reaching a hook event, so when several land on different workers at once they
# contend for the same box and starve each other past their waits — the 2026-09-02
# py3.13 CI leg failed exactly that way. `loadgroup` schedules every test sharing a
# group name onto a single worker, so they serialize against each other while the
# rest of the suite still fans out.
#
# INERT WITHOUT `--dist loadgroup`: under the default `load` scheduler xdist ignores
# the mark entirely and no error is raised, which is why pyproject.toml declares the
# flag in `addopts` (so local runs and CI schedule identically) and why the guard in
# tests/test_conftest.py asserts that declaration alongside the marks.
real_mux_e2e = pytest.mark.xdist_group(REAL_MUX_XDIST_GROUP)

# Hang ceiling for a real-tmux wait. Four consumer classes ride it: the hook-completion
# waits; the window-death wait in `test_tmux_crash_detected`, which reaches its verdict
# through a dead window rather than a hook event; the descendant-reap poll deadlines
# in `tests/test_stories_e2e.py` (DW-108), which wait on a killed child disappearing
# rather than on any session event; and the detached-fake readiness gate (DW-159) that
# both `setsid` fakes in that module splice between `child=$!` and publication, which
# waits inside bash on the child's own setsid(2) transition completing.
#
# This is a HANG DETECTOR, not a performance budget: it answers "is this session
# wedged?" and nothing else. It is deliberately NOT tuned to observed runtimes — never
# lower it to make a slow test loud, and never read a passing run as evidence about
# how fast the work is.
#
# Sized from both ends. Floor: the waits measure ~1.0s locally and 3.4-4.2s on the CI
# runner, and the worst starvation ever observed was 30.14s, so 90s is ~21x the CI
# work and ~3x that starvation — far outside anything the scheduler can do to it.
# Ceiling: `--dist loadgroup` now serializes every one of these onto ONE worker, so a
# SYSTEMIC regression pays the wait once per test rather than in parallel, and the
# Linux test job is capped at `timeout-minutes: 20` — 1200s (.github/workflows/ci.yml).
# Eleven sites (five hook-completion cases, one crash case, the three stories reap polls,
# and the readiness gate in each of the two detached fakes) nominally total 990s for
# these waits alone — sites, not collected instances: several sit in parametrized rows.
# The two gate sites cannot actually add their 180s on top: each is bounded from OUTSIDE
# by the `_run(..., timeout=120)` wall its row runs under. The gate usually fires first;
# the outer wall wins only when earlier work has used enough of that shared budget. The
# stories subprocess budgets (`_run(..., timeout=90/120)`) and other overhead sit
# OUTSIDE this constant and are additional, so this ceiling does not guarantee the whole
# job fits within its cap.
REAL_MUX_HANG_CEILING_S = 90.0


# ------------------------------------------------- private tmux server (DW-561)
# A real-tmux test must never reach the developer's DEFAULT tmux server. A server the
# first test starts keeps that test's cwd, so once pytest deletes the sandbox every
# later pane fails shell init (`getcwd: cannot access parent directories`), and leaked
# `bmad-loop-*` sessions pile up across runs. The default server may also host the
# session running the suite, so a kill that reaches it ends that session too.
#
# `TMUX_TMPDIR` is the only lever: the product builds its own tmux argv, so `-L`/`-S`
# cannot be injected, but every client it spawns (and every pane, through `$TMUX`)
# inherits the redirect. Teardown and probes name the socket with `-S` instead of
# trusting the inherited env, so a lost redirect leaks onto the default server
# without anything being killed there.


def private_tmux_socket_path(base: Path) -> Path:
    """The socket a tmux client with ``TMUX_TMPDIR=base`` and no ``TMUX`` talks to."""
    return base / f"tmux-{os.getuid()}" / "default"


@contextlib.contextmanager
def private_tmux_socket(base: Path) -> Iterator[Path]:
    """Point every tmux client in this process tree at a private server under
    ``base`` and yield its socket path; kill that server, by explicit socket, on
    exit. Fails loudly if the server still answers afterwards."""
    socket = private_tmux_socket_path(base)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TMUX_TMPDIR", str(base))
        mp.delenv("TMUX", raising=False)
        mp.delenv("TMUX_PANE", raising=False)
        try:
            yield socket
        finally:
            probe = {"capture_output": True, "text": True, "timeout": REAL_MUX_HANG_CEILING_S}
            subprocess.run(["tmux", "-S", str(socket), "kill-server"], **probe)
            alive = subprocess.run(["tmux", "-S", str(socket), "list-sessions"], **probe)
            if alive.returncode == 0:
                raise AssertionError(
                    f"private tmux server {socket} survived teardown: {alive.stdout!r}"
                )


@pytest.fixture
def private_tmux_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """One private tmux server per test; yields its socket path for ``-S`` probes.
    A short `mktemp` dir keeps the socket far below the 108-byte sun_path limit."""
    with private_tmux_socket(tmp_path_factory.mktemp("tmux")) as socket:
        yield socket


# --------------------------------------------------- reap-identity helpers (Linux)
# The identity model DW-126/DW-127 put behind every signal a test sends to a process
# it did not spawn itself: never trust a bare pid, which the kernel is free to recycle
# the instant the process is reaped. A child is named by the pair (pid, /proc start
# time) captured at spawn; a signal goes out only through a pidfd bound while that
# pair still matched. Shared here because two modules now need one model — the stories
# reap E2Es and the opencode detached-descendant row — and conftest is this suite's
# only proven cross-module import target (`tests/` has no `__init__.py`; pytest's
# prepend import mode is what puts it on sys.path).
#
# Every function below is Linux-only AT CALL TIME (/proc, os.pidfd_open). Nothing here
# touches either at import time, because this file also loads on Windows.

# A pidfd-capable kernel does not imply a pidfd-capable interpreter: uv's standalone
# CPython builds (3.13.2 measured on WSL2) ship without `os.pidfd_open` and
# `signal.pidfd_send_signal`. So gate on the attributes, never on the platform. A KERNEL
# refusal (ENOSYS/EPERM) on a build that has them still fails loudly in
# `preflight_pidfd_support`.
HAVE_PIDFD = hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
needs_pidfd = pytest.mark.skipif(
    not HAVE_PIDFD,
    reason="this Python build has no os.pidfd_open / signal.pidfd_send_signal",
)


def positive_ascii_decimal(token: str) -> bool:
    return bool(token) and token.isascii() and token.isdecimal() and any(ch != "0" for ch in token)


def proc_starttime(pid: int) -> str | None:
    """Return /proc stat field 22, or ``None`` only when the process is gone."""
    try:
        stat = Path("/proc", str(pid), "stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None

    # The comm field is parenthesized and may itself contain spaces and parens, so
    # split after the last close-paren exactly as process_host does. Malformed records
    # are observation failures, not evidence that the child disappeared.
    starttime = stat[stat.rindex(")") + 1 :].split()[19]
    if not positive_ascii_decimal(starttime):
        raise ValueError(f"malformed start time in /proc/{pid}/stat: {starttime!r}")
    return starttime


def recorded_child(pid_file: Path) -> tuple[int, str]:
    """Parse the fake CLI's exact positive-ASCII ``<pid> <starttime>`` identity."""
    raw = pid_file.read_text(encoding="utf-8")
    fields = raw[:-1].split(" ") if raw.endswith("\n") else []
    diagnostic = (
        f"{pid_file} must hold exactly two positive ASCII-decimal tokens "
        f"('<pid> <starttime>'), got {raw!r}"
    )
    valid = (
        raw.count("\n") == 1
        and len(fields) == 2
        and all(positive_ascii_decimal(field) for field in fields)
    )
    assert valid, diagnostic
    try:
        pid = int(fields[0])
    except ValueError:
        raise AssertionError(diagnostic) from None
    return pid, fields[1]


def preflight_pidfd_support() -> None:
    """Fail before a fake child is spawned if pidfd open or signalling is unavailable."""
    fd = os.pidfd_open(os.getpid())
    try:
        signal.pidfd_send_signal(fd, 0)
    finally:
        os.close(fd)


def bind_recorded_child(pid: int, starttime: str) -> int | None:
    """Bind a pidfd to the authenticated child, or return ``None`` once it is gone."""
    if proc_starttime(pid) != starttime:
        return None
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return None

    # Authenticate -> bind -> re-authenticate. Once this second check agrees, the
    # pidfd names the recorded process even if its numeric pid is later recycled.
    try:
        still_matches = proc_starttime(pid) == starttime
    except BaseException:
        os.close(fd)
        raise
    if not still_matches:
        os.close(fd)
        return None
    return fd


def kill_recorded_child(fd: int | None) -> None:
    """SIGKILL through a bound pidfd and close it; ignore only proven disappearance."""
    if fd is None:
        return
    try:
        try:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        except ProcessLookupError:
            pass
    finally:
        os.close(fd)


# Where a fake CLI records `<pid> <starttime>` for the child a teardown must reap:
# one file per task directory, under the run tree the E2E's sandbox root owns.
RECORDED_CHILD_GLOB = ".bmad-loop/runs/*/tasks/*/fake-child.pid"


@contextlib.contextmanager
def recorded_children_swept(root: Path, *, glob: str = RECORDED_CHILD_GLOB) -> Iterator[None]:
    """Reap recorded children a block abandoned before it could bind their pidfds.

    The window this closes is exactly the one in which NO fd exists yet: a test
    spawns its child inside a subprocess run and can only bind an identity after the
    run directory and its `fake-child.pid` have been discovered, so a run timeout or
    any assertion in between used to leave an otherwise valid recorded child alive.
    Cleanup there must rediscover identities from disk and authenticate them again,
    exactly as the happy path would have. Missing or malformed identities remain
    unsignalled by design because they cannot safely identify a process.

    ``glob`` names the channel the caller published on, relative to ``root``.
    It defaults to ``RECORDED_CHILD_GLOB``; callers publishing elsewhere must name
    that channel so the pre-bind cleanup can find their identities.

    Fires on exception ONLY. On a clean exit the block has already bound the fds and
    its own ``finally`` owns them; sweeping there would re-bind the same identity and
    duplicate the kill, so unwinding-only keeps exactly one owner per identity. A
    just-killed zombie can still carry its recorded start time, so a sweep that races
    an inner ``finally`` binds a zombie and SIGKILLs it — bound, therefore harmless.

    Cleanup never masks the failure that triggered it: a per-file parse or bind
    failure is downgraded to a warning naming the path left unswept, and the original
    exception always propagates.
    """
    try:
        yield
    except BaseException:
        pid_files: list[Path] = []
        try:
            pid_files.extend(root.glob(glob))
        except Exception as exc:
            _warn_unswept_child(root, exc)
        for pid_file in sorted(pid_files):
            try:
                kill_recorded_child(bind_recorded_child(*recorded_child(pid_file)))
            # Deliberately the widest net short of BaseException, against the repo's
            # usual typed-escalation doctrine: this is a best-effort cleanup running
            # DURING someone else's unwind, so anything it raises would REPLACE the
            # in-flight exception (demoting it to __context__) and abandon the
            # remaining identity files. The reachable failures alone already span
            # AssertionError (the strict parser), UnicodeDecodeError/ValueError (a
            # non-UTF-8 or malformed record, and proc_starttime's own raise),
            # IndexError (a truncated /proc line) and OSError (bind/kill); enumerating
            # them invites the next unlisted one to abort the sweep. BaseException
            # still passes, so a KeyboardInterrupt is never swallowed here.
            except Exception as exc:
                _warn_unswept_child(pid_file, exc)
        raise


def _warn_unswept_child(path: Path, exc: Exception) -> None:
    """Report best-effort cleanup failure without replacing an active exception."""
    try:
        warnings.warn(
            f"unauthenticated survivor left at {path}: {exc!r}",
            # 4, not 2: the helper and @contextmanager generator frames precede
            # contextlib's __exit__, so the warning should name the leaking `with`.
            stacklevel=4,
        )
    except Exception:
        # Warning filters may promote UserWarning to an exception, and custom warning
        # hooks can fail too. Cleanup is already handling somebody else's exception;
        # neither may replace it or prevent later identities from being swept.
        pass


def assert_run_state_lock_held(run_dir: Path) -> None:
    """Fail unless this process already owns the canonical logical state lock."""
    sidecar = runs.lock_path_for(run_dir / STATE_FILE, follow_final_symlink=False)
    with pytest.raises(OSError):
        with platform_util.file_lock(sidecar, blocking=False):
            pytest.fail("the run-state publication boundary was outside its outer lock")


def opencode_runs() -> bool:
    """Whether this host has an ``opencode`` binary that actually RUNS.

    ``shutil.which`` proves only that a name resolves to a path, and a path is
    not a working program: a stale WSL interop stub, or an npm wrapper whose
    target has been uninstalled, resolves happily and then exits nonzero on
    every invocation. Gating the live smoke on ``which`` alone therefore drove
    the whole module against a shim that could never serve a session, turning a
    host-shaped absence into a spurious failure (#294). Asking the binary to
    identify itself is the cheapest call that tells the two apart — and it
    sends no prompt, so the zero-token invariant holds.

    ``stdin=subprocess.DEVNULL`` because a shim that prompts rather than runs
    otherwise inherits the runner's tty and blocks until the timeout expires
    (measured: 4.00s stall on an inherited tty, 0.00s with DEVNULL).

    Deliberately a function and not a ``skipif`` constant beside
    ``needs_strict_codec``: a module-level constant here would spawn a
    subprocess at conftest import — on every pytest invocation, in every xdist
    worker, whether or not any opencode test was selected. Callers keep their
    own in-file ``HAVE_OPENCODE`` gate, which the ``*_live.py`` suffix
    convention requires anyway.
    """
    if (binary := shutil.which("opencode")) is None:
        return False
    try:
        probe = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


@pytest.fixture
def emulate_windows_newlines(monkeypatch):
    """Return an activator that makes `Path.write_text` translate newlines like Windows.

    With ``newline=None`` a text write maps ``\n`` to ``\r\n`` there. The translation
    is compiled into `io.TextIOWrapper`, so patching `os.linesep` cannot reproduce it;
    without this, a "no CRLF" assertion passes on Linux whether or not the fix is in.
    Call the activator after test setup so the fixture's own writes stay untranslated.
    """
    real = Path.write_text

    def write_text(self, data, encoding=None, errors=None, newline=None):
        if newline is None:
            data, newline = data.replace("\n", "\r\n"), ""
        return real(self, data, encoding=encoding, errors=errors, newline=newline)

    return lambda: monkeypatch.setattr(Path, "write_text", write_text)


@pytest.fixture
def force_tmux_backend(monkeypatch):
    """Pin the tmux transport backend by name, regardless of host platform.

    External backends discovered via the ``bmad_loop.mux_backends`` entry-point
    scan may match any platform — the herdr adapter matches win32, where tmux
    does not — so on a host with such a package installed ``get_multiplexer()``
    would select it and tests that assert tmux-specific argv/behaviour *through
    the seam* would drive the wrong backend. Forcing
    ``BMAD_LOOP_MUX_BACKEND=tmux`` selects tmux by name (the env override
    bypasses the platform predicate and ``available()``), so these tests stay
    environment-independent. On a stock POSIX box this is a no-op — tmux is
    already the default. The cache is cleared on both ends so the forced choice
    takes effect and does not leak to later tests."""
    from bmad_loop.adapters import multiplexer

    monkeypatch.setenv("BMAD_LOOP_MUX_BACKEND", "tmux")
    multiplexer.get_multiplexer.cache_clear()
    yield
    multiplexer.get_multiplexer.cache_clear()


@pytest.fixture
def force_psmux_backend(monkeypatch):
    """Pin the psmux transport backend by name, regardless of host platform.

    The mirror of :func:`force_tmux_backend`, for the tests that assert what
    happens on a transport that namespaces sessions by registry. The registry
    root is exported only when the selected backend has such a namespace, so
    without this pin those tests read the *host's* default backend — passing on
    win32 and vacuously "passing" on Linux, where tmux is selected and nothing
    is exported at all. A forced name bypasses the platform predicate and
    ``available()``, and nothing here spawns psmux, so no binary is needed."""
    from bmad_loop.adapters import multiplexer

    monkeypatch.setenv("BMAD_LOOP_MUX_BACKEND", "psmux")
    multiplexer.get_multiplexer.cache_clear()
    yield
    multiplexer.get_multiplexer.cache_clear()


def json_recursion_payload() -> str:
    """A nested value the real decoder cannot parse without recursing too deep.

    The depth is discovered rather than hardcoded. 3.13 raises at ``limit * 20``;
    3.14 decodes that iteratively and only recurses far deeper, where the
    threshold follows the C stack rather than ``sys.getrecursionlimit()``.
    Probing keeps callers regression tests for a genuine ``RecursionError``
    rather than a synthetic stand-in.
    """
    limit = sys.getrecursionlimit()
    for multiplier in (20, 100, 500, 2000):
        depth = limit * multiplier
        payload = "[" * depth + "0" + "]" * depth
        try:
            json.loads(payload)
        except RecursionError:
            return payload
    pytest.skip("the json decoder does not recurse at any probed depth on this interpreter")


def write_script_launcher(directory: Path, name: str, body: str) -> Path:
    """Write a fake CLI launcher for the host OS."""
    directory = Path(directory)
    sidecar = directory / f"{name}.py"
    sidecar.write_text(body, encoding="utf-8")
    if sys.platform == "win32":
        launcher = directory / f"{name}.cmd"
        # `\n`, not `\r\n`: write_text translates it to the CRLF cmd wants, so an
        # explicit `\r` would land on disk doubled (`\r\r\n`).
        launcher.write_text(f'@"{sys.executable}" "{sidecar}" %*\n', encoding="utf-8")
    else:
        launcher = directory / name
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{sidecar}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return launcher


def read_pid(pid_file: Path) -> int | None:
    """The pid a test child recorded in ``pid_file``, or None before it has."""
    try:
        text = pid_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return int(text) if text.isdigit() else None


def pid_gone(pid: int) -> bool:
    """Dead or a zombie awaiting its (new) parent's reap — either way no longer
    running anything."""
    if sys.platform.startswith("linux"):
        try:
            stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            return True
        return stat_line.rsplit(")", 1)[1].split()[0] in ("Z", "X")
    from bmad_loop.process_host import get_process_host

    return not get_process_host().is_alive(pid)


def wait_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    """Poll :func:`pid_gone` until it holds or ``timeout`` passes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_gone(pid):
            return True
        time.sleep(0.05)
    return pid_gone(pid)


@pytest.fixture
def reap_leftovers() -> Iterator[list[int]]:
    """Pids a failing row may have leaked; force-killed at teardown so a red row
    never leaves a long sleeper behind. Append a pid as soon as it is known,
    before the first assertion that could fail."""
    from bmad_loop.process_host import get_process_host

    pids: list[int] = []
    yield pids
    host = get_process_host()
    for pid in pids:
        if not pid_gone(pid):
            with contextlib.suppress(Exception):
                host.force_kill(pid)


class _WindowsLauncher:
    """``Path(sys.argv[0]).absolute()`` as a Windows install presents it, on any
    test host: ``str`` is the Windows path the relay registration quotes, while
    ``is_file``/``os.access`` consult a real launcher file."""

    def __init__(self, windows_path: str, real: Path) -> None:
        self._windows, self._real = windows_path, real
        self.name = "bmad-loop.exe" if os.name == "nt" else "bmad-loop"

    def absolute(self) -> _WindowsLauncher:
        return self

    def is_file(self) -> bool:
        return self._real.is_file()

    def __fspath__(self) -> str:
        return os.fspath(self._real)

    def __str__(self) -> str:
        return self._windows


def windows_relay_builder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, windows_path: str):
    """The real `install._hook_command`, run as a Windows install at
    ``windows_path`` would run it (WindowsProcessHost quoting), on any test host.
    The Windows identity is patched in only for the duration of each call, so the
    result can stand in for `_hook_command` wherever a caller imported it."""
    import bmad_loop.install as install_mod
    from bmad_loop.process_host import WindowsProcessHost

    launcher = tmp_path / "windows-launcher" / "bmad-loop"
    launcher.parent.mkdir(exist_ok=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    real = install_mod._hook_command

    def build(project, profile, canonical_event):
        with monkeypatch.context() as m:
            m.setattr(install_mod.sys, "argv", [windows_path])
            m.setattr(install_mod, "Path", lambda raw: _WindowsLauncher(raw, launcher))
            m.setattr(install_mod, "get_process_host", WindowsProcessHost)
            return real(project, profile, canonical_event)

    return build


# ---- host-shell verify/lifecycle stub commands (single platform-detection spot) ----
# The engine runs verify/plugin-lifecycle commands via the host shell (`sh -c` on
# POSIX, `cmd /c` on Windows), so tests that assert on that machinery need commands
# both shells honor. These build them per-OS in one place instead of each test file
# re-deriving the win32 branch.

_OK = "exit 0"  # cross-platform always-success verb (both `cmd /c` and `sh -c` honor it)
# Its counterpart. `false`, the POSIX reflex, is *not* the same thing on Windows:
# cmd has no such verb, so it reads as a broken environment rather than a failing
# check (issue #302) — an ordinary-failure test written with it asserts nothing.
_FAIL = "exit 1"
_RUN = "%BMAD_LOOP_RUN_DIR%" if sys.platform == "win32" else "$BMAD_LOOP_RUN_DIR"


def _file_exists_cmd(path) -> str:
    """Shell verify command (run via shell=True) exiting 0 iff `path` exists, on the
    host's shell — `test -f` (POSIX) / `if exist` (Windows cmd) — so the verify-gate
    tests drive the real machinery on either OS, not a POSIX-only `test` that cmd
    rejects with "'test' is not recognized"."""
    if sys.platform == "win32":
        return f'if exist "{path}\\NUL" (exit 1) else if exist "{path}" (exit 0) else (exit 1)'
    return f'test -f "{path}"'


def assert_multiline_notice_keeps_its_lines(run_dir: Path, title: str, notice: str) -> None:
    """A `gates.notify(..., multiline=True)` notice in ATTENTION: its header record
    (the one carrying ``title``) holds the notice's first line unfolded (no
    ` ⏎ `), and the next ATTENTION line is the notice's second line. Ablation:
    drop the site's `multiline=True` and the notice folds onto the header line."""
    lines = (run_dir / "ATTENTION").read_text(encoding="utf-8").splitlines()
    (header,) = [i for i, ln in enumerate(lines) if title in ln]
    first, second = notice.splitlines()[:2]
    assert " ⏎ " not in lines[header]
    assert lines[header].endswith(first)
    assert lines[header + 1] == second


def scripted_verify_runner(expected_root: Path, next_results):
    """Return a scripted ``run_verify_commands`` double that pins its cwd.

    ``next_results`` is a zero-argument callable so callers can return one fixed
    result list, advance an iterator, or provide an iterator fallback without
    this helper changing the scenario's existing script semantics.
    """
    expected = expected_root.resolve()

    def run(_policy, cwd: Path):
        actual = cwd.resolve()
        assert (
            actual == expected
        ), f"scripted verify runner called in the wrong root: expected {expected}, got {actual}"
        return next_results()

    return run


def passes_once(marker) -> str:
    """Return a host-shell command that succeeds once, then fails.

    ``marker`` must be an explicit absolute path outside the worktree. Verify
    commands receive no ``BMAD_LOOP_RUN_DIR`` environment variable, and a marker
    inside the worktree can be removed by rollback between the two executions.
    """
    if sys.platform == "win32":
        win = str(marker).replace("/", "\\")
        return f'if exist "{win}" (exit 1) else (type nul > "{win}")'
    return f'test ! -f "{marker}" && touch "{marker}"'


# A tool no host has: sh exits 127, cmd exits 1 with "is not recognized" (#302).
# Both classify as verify environment faults — the point of the tests using it.
MISSING_TOOL_CMD = "definitely-not-a-real-cmd-302"


def _self_disarming_cmd(project_dir: Path, stem: str = "check") -> str:
    """A verify command that passes once, then breaks its own environment — the
    seeded-worktree fault of issue #126.

    POSIX: a script that drops its own exec bit, so the next run dies rc=126.
    win32: cmd has no exec bit, and a batch file cannot disarm itself at all
    (cmd re-reads it per line, so deleting or renaming it kills the *current*
    run with "The batch file cannot be found."). The win32 twin therefore burns
    a flag file and reaches for a tool that is not there on the second run —
    cmd's own "is not recognized", the env fault of #302. A `.sh` command would
    be worse than useless here: cmd hands it to the file association, which pops
    an interactive picker mid-suite (#292)."""
    if sys.platform == "win32":
        armed = project_dir / f"{stem}.armed"
        armed.write_text("", encoding="utf-8")
        return f'if exist "{armed}" (del "{armed}") else ({MISSING_TOOL_CMD})'
    script = project_dir / f"{stem}.sh"
    script.write_text(f'#!/bin/sh\nchmod 644 "{script}"\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return f'"{script}"'


def _write_check_script(project_dir: Path, stem: str = "check") -> tuple[Path, str]:
    """An always-passing verify script for the host shell. Returns (script, command)."""
    if sys.platform == "win32":
        script = project_dir / f"{stem}.cmd"
        script.write_text("@exit /b 0\n", encoding="utf-8")
    else:
        script = project_dir / f"{stem}.sh"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return script, f'"{script}"'


def _disarm_check_script(script: Path) -> None:
    """Break the script the way the host shell notices: POSIX drops the exec bit
    (rc=126); cmd has no exec bit, so the file goes away (#302)."""
    if sys.platform == "win32":
        script.unlink()
    else:
        script.chmod(0o644)


def _touch_run(marker: str) -> str:
    if sys.platform == "win32":
        return f'type nul > "{_RUN}\\{marker}"'
    return f'touch "{_RUN}/{marker}"'


def _exists_run(marker: str) -> str:
    if sys.platform == "win32":
        return (
            f'if exist "{_RUN}\\{marker}\\NUL" (exit 1) '
            f'else if exist "{_RUN}\\{marker}" (exit 0) else (exit 1)'
        )
    return f'test -f "{_RUN}/{marker}"'


def _seeded_then_touch(rel: str, marker: str) -> str:
    if sys.platform == "win32":
        norm_rel = rel.replace("/", "\\")
        return (
            f'if exist "{norm_rel}\\NUL" (exit 1) '
            f'else if exist "{norm_rel}" (type nul > "{_RUN}\\{marker}") else (exit 1)'
        )
    return f'test -f "{rel}" && touch "{_RUN}/{marker}"'


SPRINT_TEMPLATE = {
    "generated": "01-06-2026 10:00",
    "last_updated": "01-06-2026 10:00",
    "project": "sandbox",
    "project_key": "NOKEY",
    "tracking_system": "file-system",
    "development_status": {},
}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def hold_integration_lock(project: ProjectPaths) -> contextlib.AbstractContextManager[None]:
    """Another run's integration, as the OS lock sees it: a raw in-process hold on
    the integration lock file. It conflicts with the engine's non-blocking acquire
    on both flock and msvcrt (two descriptors), and bypasses the lock's per-thread
    re-entrancy map, which only tracks `integration_lock` holds."""
    return platform_util.file_lock(integrationlock.lock_path(project.project))


def submodule_source(path: Path, filename: str, content: str) -> Path:
    """Create ``path`` as a one-commit repository tracking ``filename``: the source a
    test's ``git submodule add`` clones from. It is not a sandbox. The project under
    test still comes from a sandbox fixture, and the source sits outside that project
    (``tmp_path`` or beside the sandbox). Built per test because the clone reads it.
    Commit identity and signing are pinned on the command line, so the repository
    carries no config."""
    path.mkdir()
    git(path, "init", "-q")
    (path / filename).write_text(content, encoding="utf-8")
    ident = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")
    git(path, "add", filename)
    git(path, *ident, "commit", "-q", "-m", "submodule source")
    return path


def remove_tree(path: Path) -> None:
    """``shutil.rmtree`` that also removes a tree holding READ-ONLY files.

    Git writes every loose object ``0444``, and on Windows ``DeleteFile`` refuses a
    file carrying the READONLY attribute (``WinError 5``), so a bare
    ``shutil.rmtree(repo / ".git")`` — the way a test turns a sandbox into "not a git
    repository" — dies on the first object it reaches there. POSIX never takes that
    arm: unlink consults the parent directory's mode, never the entry's own. The bit
    is cleared file by file up front rather than through ``rmtree``'s ``onerror``,
    which 3.12 deprecates in favour of an ``onexc`` that 3.11 does not have.

    Symlinks are not followed: ``os.walk`` lists a linked directory under ``dirs``
    without descending (``followlinks=False``), and a linked file is skipped, so a
    link out of the tree never passes the write bit through to its target."""
    for root, _dirs, files in os.walk(path):
        for name in files:
            entry = os.path.join(root, name)
            if not os.path.islink(entry):
                os.chmod(entry, stat.S_IREAD | stat.S_IWRITE)
    shutil.rmtree(path)


_REAL_OS_REPLACE = os.replace
_REAL_WIN32_REPLACE_AT = win32_at.replace_at


def real_publish_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None) -> None:
    """The rename a :func:`patch_publish_rename` interceptor falls through to.

    ``os.replace``'s shape, routed to the syscall the arm actually publishes with:
    a path-based rename is ``os.replace``, a dir_fd-relative one is ``os.replace``
    on POSIX and ``win32_at.replace_at`` on Windows (where ``os.replace`` refuses
    ``dir_fd`` outright). Bound to the ORIGINALS at import, so calling it from
    inside the interceptor never re-enters the patch."""
    if src_dir_fd is None and dst_dir_fd is None:
        _REAL_OS_REPLACE(src, dst)
    elif platform_util.DIR_FD_ANCHORED_WRITES:
        _REAL_OS_REPLACE(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
    else:
        _REAL_WIN32_REPLACE_AT(src_dir_fd, src, dst_dir_fd, dst)


def patch_publish_rename(monkeypatch: pytest.MonkeyPatch, fn) -> None:
    """Route every rename a writer publishes with through ``fn``, on either arm.

    ``fn(src, dst, *, src_dir_fd=None, dst_dir_fd=None)`` — ``os.replace``'s shape,
    because on POSIX that IS the floor every publish reaches: the path-based
    ``atomic_replace`` and the confined writer's anchored arm (a bare
    dir_fd-relative ``os.replace``, #593) alike, so one patch covers both the
    row's ablation and a reversion to the hand-rolled ``tmp + atomic_replace``.
    Windows' anchored arm renames through ``win32_at.replace_at`` (handle-relative
    ``NtSetInformationFile``; ``os.replace`` is never called), so a test patching
    only ``os.replace`` fires on nothing there and passes having faulted nobody.
    That name is patched too, with the argument order adapted, on the arm where
    it is live. ``fn`` falls through with :func:`real_publish_rename`."""
    monkeypatch.setattr(os, "replace", fn)
    if win32_at.AVAILABLE:

        def _at(src_dir_fd: int, src: str, dst_dir_fd: int, dst: str) -> None:
            fn(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr(win32_at, "replace_at", _at)


NOISY_GIT_KEY = "core.fsyncMethod"
NOISY_GIT_VALUE = "bmad-loop-not-a-method"


def make_git_noisy(repo: Path) -> str:
    """Give `repo` a git config that writes to stderr while still exiting 0, and
    return the warning text.

    The suite's only host-noise dimension. An unknown VALUE for a known KEY is a
    `warning:` on stderr at rc 0, not an error — measured at git 2.55.0 for every
    subcommand verify.py reads text from. Without it no row in the #442 family is
    falsifiable, because a quiet git makes the merged and stdout-alone reads
    indistinguishable.

    Measures rather than predicting. `core.fsyncMethod` only exists from git 2.36,
    and below that the key is simply UNKNOWN, which git ignores in silence — so on an
    older git every caller of this helper would pass with the bug restored. That is a
    vacuous green, not a pass, so this skips instead, naming the version it saw. CI is
    always on the exercising side. Same argument as `needs_strict_codec` in
    tests/test_verify.py, which probes the codec rather than inferring it from the
    locale."""
    git(repo, "config", NOISY_GIT_KEY, NOISY_GIT_VALUE)
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    if proc.returncode != 0 or not proc.stderr.strip():
        version = subprocess.run(
            ["git", "-C", str(repo), "version"], capture_output=True, text=True
        ).stdout.strip()
        pytest.skip(f"{version} does not warn at rc 0 for an unknown {NOISY_GIT_KEY} value")
    return proc.stderr.strip()


# ------------------------------------------------ machine-readable CLI output


def machine_json(argv, capsys, *, rc: int = 0, err_contains: str | None = None):
    """Run a `--json` CLI command and parse the WHOLE of stdout — parsing the
    full stream (not a substring) is itself the assertion that nothing but the
    document is printed (the machine.py purity contract).

    `rc` is the expected exit code, and it is not always 0: a command may report
    a negative verdict through its exit status while still owing the caller a
    complete document. Only stdout purity is being asserted here, not success.

    `err_contains` guards the other stream. The default — stderr is *empty* — is
    the strict form and the one to reach for; pass a substring only for a command
    that documents chatter there, as `probe-adapter --json` does by routing its
    human `ok:` trailer to stderr so stdout stays the document alone. That is an
    opt-in to a different assertion, never a waiver: the substring must be
    present, so a trailer that silently moves back to stdout still fails.
    """
    assert cli.main(argv) == rc
    out, err = capsys.readouterr()
    if err_contains is None:
        assert err == ""
    else:
        assert err_contains in err
    return json.loads(out)


def make_validate_document(findings, *, mode: str = "sprint", spec_folder: str = ""):
    """Build a REAL `validate --json` document from (check, severity, message,
    detail) tuples, for tests that need to *stub* one rather than run validate.

    A sibling of machine_json, not an extension of it: that helper drives
    cli.main + capsys to assert stdout purity, so it can only ever produce the
    document a real run happens to emit on the host. Callers here need a chosen
    document (a specific severity mix, a specific detail shape) and no
    subprocess.

    It is built by driving the same ValidationReport -> validate_document path
    the CLI drives, so the shape cannot drift from the contract by being
    hand-written. Going through ValidationReport.add also means its assert
    (checks.py) rejects invented check ids: a test cannot quietly pin behaviour
    to a check that does not exist.
    """
    report = ValidationReport()
    for check, severity, message, detail in findings:
        report.add(check, severity, message, detail)
    return documents.validate_document(report, mode, spec_folder)


@pytest.fixture(scope="session", autouse=True)
def _isolate_ambient_git_ignores(tmp_path_factory: pytest.TempPathFactory):
    """Shadow the two ignore sources git reads from OUTSIDE the repo, for every test.

    Developer boxes routinely carry `.claude/` or `.codex/` in a global gitignore —
    ignoring your AI tooling everywhere is the obvious thing to do — and without this
    the shield tests silently measure that instead of the shield. The failure is not
    only a red: a global `.codex/` makes `git add -A` skip the hook config, so the
    file the test believes it TRACKED is untracked, the tracked-file filter is never
    reached, and `ls-files -ci --exclude-standard` answers "" because an untracked
    file is not tracked-and-ignored. The test passes having exercised nothing.

    Two sources, and both are needed: `core.excludesFile` from `~/.gitconfig`
    (suppressed by pointing GIT_CONFIG_GLOBAL at a file that does not exist), and its
    documented fallback `$XDG_CONFIG_HOME/git/ignore`, which still applies once the
    key is unset. Session-scoped so `_project_template`'s own `add -A` is covered too.

    `GIT_CONFIG_NOSYSTEM` is deliberately NOT set, for the reason
    `test_shield_falls_back_to_home_when_xdg_is_relative` records: it would suppress
    Git-for-Windows' system `core.autocrlf` and make unrelated tracked files read as
    modified. A system-level excludes file therefore stays reachable — tests that
    depend on a path really being tracked assert that as a precondition."""
    env = tmp_path_factory.mktemp("git-env")
    mp = pytest.MonkeyPatch()
    mp.setenv("GIT_CONFIG_GLOBAL", str(env / "no-such-gitconfig"))
    mp.setenv("XDG_CONFIG_HOME", str(env / "xdg"))
    yield
    mp.undo()


class StateRootAllocator:
    """Hands out distinct, freshly created state roots under one per-worker base.

    Linear by construction: `allocate` does one `mkdir` (two on the first child of a
    bucket) and never lists a directory. `tmp_path_factory.mktemp` does not have that
    property — pytest's numbered-dir allocation scans the parent for the highest
    existing suffix on every call, so one numbered state root per test made the
    autouse fixture quadratic in the tests a worker had already run, and every
    ordinary `tmp_path` allocation scanned those roots too because they shared its
    parent. The counter is plain per-instance state: each xdist worker is its own
    process with its own session fixture, so no two allocators share a base.

    Children are bucketed `BUCKET_SIZE` to a directory so no directory ever holds
    more than that many entries. `mkdir` without `exist_ok` is the distinctness
    proof: an existing path is an error, never a silently shared root. Names stay
    short (`state0/b3/s17`) so no root is longer than the `state-rootN` it replaced
    — Windows path budgets are measured from here."""

    BUCKET_SIZE = 256

    def __init__(self, base: Path) -> None:
        self.base = base
        self._allocated = 0

    def allocate(self) -> Path:
        index = self._allocated
        self._allocated += 1
        bucket, slot = divmod(index, self.BUCKET_SIZE)
        bucket_dir = self.base / f"b{bucket}"
        if slot == 0:
            bucket_dir.mkdir()
        root = bucket_dir / f"s{slot}"
        root.mkdir()
        return root


def point_state_root(mp: pytest.MonkeyPatch, allocator: StateRootAllocator) -> Path:
    """Aim `BMAD_LOOP_STATE_DIR` at a fresh root, through ``mp`` so ``mp.undo()``
    restores the operator's own value (or its absence). The only variable touched."""
    root = allocator.allocate()
    mp.setenv(envvars.STATE_DIR, str(root))
    return root


@pytest.fixture(scope="session")
def _state_root_allocator(tmp_path_factory: pytest.TempPathFactory) -> StateRootAllocator:
    """One numbered base per worker session; every per-test root is a child of it."""
    return StateRootAllocator(tmp_path_factory.mktemp("state"))


@pytest.fixture(autouse=True)
def _isolate_state_root(_state_root_allocator: StateRootAllocator, monkeypatch):
    """Point the user-scoped state root at a per-test temp dir, for every test.

    `runs.state_root()` resolves to `~/.local/state/bmad-loop` (POSIX) or
    `%LOCALAPPDATA%\\bmad-loop\\state` (win32) when nothing overrides it, and the
    run control plane does not merely *read* that location — it mkdirs into it.
    Without this every test that constructs an adapter would write into the
    developer's (or the CI runner's) real state directory and leave it there, one
    stray tree per run id, on a path no fixture cleans up.

    One variable is enough: `BMAD_LOOP_STATE_DIR` is checked before the platform
    cascade and outranks all of it, so this cannot be defeated by whatever
    XDG/LOCALAPPDATA the host happens to export.

    Deliberately NOT a blanket reset of HOME / USERPROFILE / LOCALAPPDATA /
    XDG_STATE_HOME. Those are not ours: git reads HOME (`install`'s shield
    probes it), the coding CLIs discover their own config under them, and
    `sanitize.redact_home` measures against the real one — shadowing them
    suite-wide would change what unrelated tests measure, which is the argument
    `_isolate_ambient_git_ignores` makes for shadowing only the two it must.
    Tests that grade the cascade itself `delenv` this variable and monkeypatch
    the ones they need, and share this fixture's monkeypatch instance, so the
    override comes off cleanly for exactly that test."""
    point_state_root(monkeypatch, _state_root_allocator)


# The absolute pwsh the psmux backend resolves to under the suite (see
# `_isolate_mux_registry`).
PINNED_PWSH = r"C:\Program Files\PowerShell\7\pwsh.exe"
# The absolute psmux the parked-window trailer calls under the suite: a space
# and an apostrophe, so every trailer assertion exercises the quoting.
PINNED_PSMUX = r"C:\Program Files\psmux's build\psmux.exe"


# What the stubbed `install.cli_version` reports: newer than any floor a shipped
# profile declares in `hooks.event_min_versions`.
STUB_CLI_VERSION = (999, 0, 0)


@pytest.fixture(autouse=True)
def _stub_cli_version(monkeypatch):
    """Answer the hook-event version gate (#865) without running a real CLI.

    `install.gated_hook_events` spawns `<binary> --version` for a profile that
    declares `hooks.event_min_versions` (claude). Unstubbed, what `init` and
    worktree provisioning register would depend on whether the host happens to
    have `claude` on PATH, and how new it is — a developer box and a CI runner
    would register different events. Tests of the gate itself patch over this, or
    call the real probe they captured at import."""
    monkeypatch.setattr(install, "cli_version", lambda profile: STUB_CLI_VERSION)


@pytest.fixture(autouse=True)
def _isolate_user_skill_roots(monkeypatch, tmp_path_factory):
    """Pin the home directory and environment the skill locator reads.

    `skill_locate.scope_for` resolves each profile's `[user_skills]` roots
    against the user's home and checks their disabler variables (CLAUDE_CONFIG_DIR,
    CODEX_HOME, ...) in bmad-loop's environment. Unpinned, a developer with
    `npx skills add -g` or an exported CODEX_HOME would see results CI never does.
    The home is an empty base-temp dir (never created per test). Tests of real
    behaviour pass `home=` / `environ=` or monkeypatch these seams."""
    empty = tmp_path_factory.getbasetemp() / "no-user-skill-home"
    monkeypatch.setattr(skill_locate, "user_home", lambda: empty)
    monkeypatch.setattr(skill_locate, "ambient_environ", lambda: {})


@pytest.fixture(autouse=True)
def _isolate_mux_registry(monkeypatch):
    """Keep the psmux registry root, and the inside-a-pane marker, out of the
    cross-test environment.

    `runs.export_psmux_registry_root` writes `PSMUX_DATA_DIR` into `os.environ`
    directly — that IS its contract, since every psmux verb inherits the process
    environment — so any test that runs `cli.main` leaves the root of ITS temp
    state dir behind for every later test in the worker. Two of them care: the
    live psmux gate reads the default registry to prove a session is NOT visible
    there, and a stale root would make that read answer about a temp directory
    instead. `delenv` rather than `setenv`: monkeypatch then restores the
    operator's own value (or its absence) at teardown regardless of what the code
    under test put there, and unset is the state the tests that assert an override
    are written against.

    ``TMUX``/``TMUX_PANE`` go with it, for the developer half of the same problem:
    a multiplexer sets them on every pane child, so running the suite from inside
    tmux or psmux would otherwise put every test in the run inside a pane. The
    registry export no longer cares (it derives either way, and a test asserts
    exactly that), but `PsmuxMultiplexer._display_message` does branch on ``TMUX``,
    and the live module builds envs that assume it is absent.

    ``PSMUX_BARE_ENV`` too: bmad-loop does not support that mode and the psmux
    backend warns once per process about it, so a developer whose profile sets
    it would otherwise start every worker with the warning already spent (and
    an unexpected stderr line in whichever test spawned psmux first).

    The backend's record of the root it *displaced* is reset on the same rule
    and for a sharper reason: it is written by the same export, it survives in
    module state rather than in the environment (which is the whole point of
    it), and a leftover value makes `legacy_registries()` hand every later test
    an extra registry to sweep.

    `runs._SETTLED_PROJECT` is reset on the same rule: the export records the
    project it configured, and the ownership gate reads it, so a leftover would
    judge a later test's sessions against an earlier test's project. Its record
    of refused kills (`runs._REFUSED_KILLS`) likewise.

    The psmux backend's `pwsh` resolution is pinned to ``PINNED_PWSH`` and its
    per-process PowerShell version answers are seeded with that path admitted:
    every psmux window launch resolves and probes pwsh first, and the unit tests
    that fake `subprocess.run` for psmux would otherwise hand the probe a psmux
    answer (or, on a host without pwsh, find nothing to resolve) and see every
    launch refused. The pinned path holds a space, as a default install under
    Program Files does. Tests of the gate itself, and the live module,
    reset the answers to empty; the live module also restores real resolution.
    The psmux path the parked-window trailer bakes in is pinned to
    ``PINNED_PSMUX`` likewise, so trailer assertions do not depend on whether
    the host has psmux installed."""
    from bmad_loop.adapters import psmux_backend

    monkeypatch.delenv(runs.PSMUX_DATA_DIR, raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("PSMUX_BARE_ENV", raising=False)
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", None)
    monkeypatch.setattr(psmux_backend.PsmuxMultiplexer, "_pwsh_path", lambda self: PINNED_PWSH)
    monkeypatch.setattr(psmux_backend.PsmuxMultiplexer, "_psmux_path", lambda self: PINNED_PSMUX)
    monkeypatch.setattr(psmux_backend, "_PWSH_VERSIONS", {PINNED_PWSH: "7.6.6"})
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", None)
    monkeypatch.setattr(runs, "_REFUSED_KILLS", [])


def seed_project_files(root: Path) -> ProjectPaths:
    """Write the sandbox's file tree under ``root`` (which must not exist yet).

    The ONE definition of what a sandbox holds before Git: `_project_template` commits
    exactly this, and `project_tree` hands it out with no repository at all, so the
    two fixtures cannot drift into describing different projects."""
    paths = ProjectPaths(
        project=root,
        implementation_artifacts=root / "_bmad-output" / "implementation-artifacts",
        planning_artifacts=root / "_bmad-output" / "planning-artifacts",
    )
    paths.implementation_artifacts.mkdir(parents=True)
    paths.planning_artifacts.mkdir(parents=True)
    (root / "src.txt").write_text("original\n")
    (root / ".gitignore").write_text(".bmad-loop/runs/\n")  # as `bmad-loop init` would
    return paths


@pytest.fixture(scope="session")
def _project_template(
    tmp_path_factory: pytest.TempPathFactory, _isolate_ambient_git_ignores: None
) -> Path:
    """Master sandbox repo, built once per xdist worker. NEVER hand this path to
    a test — a mutation would poison every later test in the worker; tests get
    disposable copies via `project`. (Do not chmod it read-only either: copytree
    preserves modes, so the copies would inherit it and break every write.)"""
    root = seed_project_files(tmp_path_factory.mktemp("project-template") / "sandbox").project
    _commit_template(root)
    return root


def _commit_template(root: Path) -> None:
    """Turn a seeded template tree into its one-commit `main` repo: the setup every
    session template shares, so the v7 template cannot drift from `_project_template`."""
    git(root, "init", "-q", "-b", "main")
    # `git init` seeds 14 dead `*.sample` hooks nothing here reads, and every test
    # replicated all 14 through `project`'s copytree. Drop the files only — NOT via
    # `git init --template=` (an empty template also drops `.git/hooks/` itself and
    # `.git/info/exclude`, which tests do depend on: three sites write
    # `.git/hooks/pre-commit` with no mkdir, and the install tests read info/exclude).
    for sample in (root / ".git" / "hooks").glob("*.sample"):
        sample.unlink()
    # Local config: copies (and their worktrees) inherit it via the copied .git/config.
    git(root, "config", "user.email", "test@test")
    git(root, "config", "user.name", "test")
    git(root, "config", "core.fsync", "none")  # cheapen commits; old git ignores unknown keys
    # `git commit` ends by spawning `git maintenance run --auto --quiet --detach`
    # (traced on git 2.55). That child DETACHES, so it outlives the commit and this
    # fixture both, and it writes under `.git/objects/` in the template while later
    # tests are already copytree-ing it: `objects/maintenance.lock` is listed by
    # scandir, unlinked by the detached child, and gone by the time copy2 opens it,
    # failing one arbitrary test on `[Errno 2]` for a file nothing asked for. Disable
    # the writer rather than teach the copy to tolerate it — an `ignore=` pattern on
    # the copy would also silently skip a lock that did matter. The copies inherit
    # this via the copied .git/config, so what they commit cannot re-arm it either.
    git(root, "config", "maintenance.auto", "false")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")


def copy_project(template: Path, root: Path) -> ProjectPaths:
    """A private copytree of the template repo at ``root``: its own `.git` directory,
    index, refs and hooks, nothing linked back to the template or any other copy."""
    shutil.copytree(template, root)
    return ProjectPaths(
        project=root,
        implementation_artifacts=root / "_bmad-output" / "implementation-artifacts",
        planning_artifacts=root / "_bmad-output" / "planning-artifacts",
    )


def grant_plugin(root: Path, name: str, *, store_project: Path | None = None) -> GrantSet:
    """An operator grant for the project plugin ``name`` discovered under ``root``
    (``root/.bmad-loop/plugins/<name>``), as the frozen `GrantSet` a launch would
    thread to `PluginRegistry.build` / `Engine(plugin_grants=...)`.

    The digest is taken NOW, so write the plugin's final bytes (absolute markers
    included) first. Snapshots land under the autouse-isolated state root. With
    ``store_project`` the grant is also persisted to that project's out-of-tree
    store, for code paths that read the store themselves."""
    from bmad_loop.plugins.digest import read_tree
    from bmad_loop.plugins.grants import GrantRecord
    from bmad_loop.plugins.loader import USER_PLUGINS_REL
    from bmad_loop.plugins.store import save_grants

    tree = read_tree(root / USER_PLUGINS_REL / name)
    rel = (USER_PLUGINS_REL / name).as_posix()
    record = GrantRecord.from_tree(name, rel, tree, "2026-10-10T00:00:00Z")
    owner = store_project if store_project is not None else root
    if store_project is not None:
        save_grants(store_project, [record], expected=None)
    return GrantSet(records=(record,), snapshot_root=runs.plugin_snapshots_root(owner))


@pytest.fixture
def project(tmp_path: Path, _project_template: Path) -> ProjectPaths:
    """Git repo with BMAD-shaped artifact dirs and an initial commit — a copytree
    clone of the per-worker template, so no git subprocesses per test (git spawn
    plus fsync made this fixture ~3s per test on Windows CI)."""
    return copy_project(_project_template, tmp_path / "sandbox")


V7_GITIGNORE = ".bmad-loop/runs/\n_bmad/custom/*.user.toml\n"


@pytest.fixture(scope="session")
def _project_template_v7(
    tmp_path_factory: pytest.TempPathFactory, _isolate_ambient_git_ignores: None
) -> Path:
    """The v7 twin of `_project_template`, built once per xdist worker and never
    handed to a test: a committed v7 install with `DEFAULT_TREE` as a tracked store
    inside the checkout (layout T1, upstream's default). The personal config layer is
    gitignored as `bmad setup` leaves it, so it exists in every copy but is never
    committed — which is what makes a worktree miss `active_initiative`."""
    root = tmp_path_factory.mktemp("project-template-v7") / "sandbox"
    root.mkdir()
    (root / "src.txt").write_text("original\n", encoding="utf-8")
    (root / ".gitignore").write_text(V7_GITIGNORE, encoding="utf-8")
    write_ticket_tree(install_bmad_v7(root), DEFAULT_TREE)
    _commit_template(root)
    return root


@pytest.fixture
def project_v7(tmp_path: Path, _project_template_v7: Path) -> V7Layout:
    """A private copytree of the v7 template at `tmp_path / "sandbox"`, like `project`."""
    root = tmp_path / "sandbox"
    shutil.copytree(_project_template_v7, root)
    return v7_layout(root)


def _store_repo(store: Path) -> None:
    """Make ``store`` its own git repository with its contents committed."""
    git(store, "init", "-q", "-b", "main")
    git(store, "config", "user.email", "store@example.invalid")
    git(store, "config", "user.name", "store")
    git(store, "add", "-A")
    git(store, "commit", "-q", "-m", "store")


@pytest.fixture
def project_v7_store_repo(project_v7: V7Layout) -> Iterator[V7Layout]:
    """`project_v7` with the ticket store (`_bmad-output`) turned into its own git
    repository NESTED in the code checkout and gitignored by it — layout T3. The
    code repo stops tracking the store (one commit), the store repo commits it."""
    root, rel = project_v7.project, project_v7.output_folder.relative_to(project_v7.project)
    git(root, "rm", "-r", "-q", "--cached", rel.as_posix())
    with (root / ".gitignore").open("a", encoding="utf-8") as f:
        f.write(f"/{rel.as_posix()}/\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "-q", "-m", "the store is its own repository")
    _store_repo(project_v7.output_folder)
    yield project_v7
    remove_tree(project_v7.output_folder / ".git")


@pytest.fixture
def project_v7_external_store(project_v7: V7Layout, tmp_path: Path) -> Iterator[V7Layout]:
    """`project_v7` with the ticket store moved OUTSIDE the project into its own git
    repository and `output_folder` set to its absolute path — layout T4."""
    root = project_v7.project
    rel = project_v7.output_folder.relative_to(root).as_posix()
    store = tmp_path / "store"
    shutil.move(str(project_v7.output_folder), str(store))
    config = root / "_bmad" / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            '"{project-root}/_bmad-output"', json.dumps(str(store))
        ),
        encoding="utf-8",
    )
    git(root, "rm", "-r", "-q", "--cached", rel)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "the store moved out")
    _store_repo(store)
    yield v7_layout(root, initiative=project_v7.initiative, output_folder=str(store))
    remove_tree(store / ".git")


@pytest.fixture
def project_tree(tmp_path: Path) -> ProjectPaths:
    """The `project` file tree at the same `tmp_path / "sandbox"` spot, with NO Git.

    For tests whose assertion and exercised code path never consult a repository:
    it skips the `.git` copy entirely. Opt in explicitly and only with a reason —
    nothing here guesses from a test's name, and nothing creates a repository lazily
    if the code under test turns out to want one. Code that does reach Git finds no
    repository here and may DEGRADE rather than fail, so a green run on this fixture
    is not by itself evidence that Git was incidental — read the exercised path.
    Anything that commits, diffs, stashes, installs hooks or reads `HEAD` stays on
    `project`.

    Admitted so far, each on two grounds — the product path is Git-free by reading
    (every TUI Git contact goes through `verify._run_git`, only on launch, decision
    publish, story-checkpoint subject and re-arm; nothing reads `.git` directly) AND
    the test measured zero subprocess spawns on `project`: `test_sprintstatus.py`
    parsing, `test_tui_data.py` config/ledger/sprint readers, and `test_tui_app.py`
    render, input, layout and lifecycle rows that never reach one of those actions."""
    return seed_project_files(tmp_path / "sandbox")


# --------------------------------------- divergent roots (`repo_root` override)
#
# A `repo_root:` key in _bmad/bmm/config.yaml is the shape where `paths.project` and
# `paths.repo_root` name different directories. Under `isolation = "none"` any such
# key is supported; under `isolation = "worktree"` only a `repo_root` that CONTAINS
# the project is (`bmadconfig.worktree_isolation_conflict` refuses a disjoint one),
# and `ProjectPaths.rebased` keeps the project's offset inside the mount (DW-379).
# The `project` fixture above sets no override, so `repo_root == project` there and
# nothing built on it can tell the two apart. These helpers centralize the shared
# marker probes, config writer, and nested builder so new coverage does not have to
# re-derive those load-bearing pieces.

# Two markers, one per root. A row that plants both and probes each pins the cwd
# from BOTH directions — the marker only `repo_root` holds must pass AND the one
# only `project` holds must fail. The positive probe identifies `repo_root`; the
# negative probe rules out the tempting `project` regression explicitly.
MARKER_IN_REPO_ROOT = "only-in-repo-root.txt"
MARKER_IN_PROJECT = "only-in-project.txt"

# RELATIVE probes on purpose: an absolute path answers the same from any cwd, so
# only a relative one is cwd-sensitive — and `_file_exists_cmd` keeps it honest on
# both host shells rather than a POSIX-only `test` cmd rejects.
REPO_ROOT_MARKER_CMD = _file_exists_cmd(MARKER_IN_REPO_ROOT)
PROJECT_MARKER_CMD = _file_exists_cmd(MARKER_IN_PROJECT)


def plant_root_markers(*, repo_root: Path, project: Path) -> None:
    """Plant one marker in each root, for a two-direction cwd probe.

    Deliberately plain untracked files: an engine row's baseline snapshot
    (`Engine._dev_phase` stamps `baseline_untracked` from `workspace.root`)
    absorbs anything planted before the run, so these cannot themselves satisfy
    proof-of-work and the row still needs real session work to pass its gate.

    KEYWORD-ONLY, and the two roots must differ. Both parameters are `Path`, so
    positionally a swapped call type-checks, runs, and grades the OPPOSITE
    direction to the one its row claims; and handed the collapsed `project`
    fixture (`repo_root == project`, the default) both markers land in one tree,
    where every probe passes from either cwd and the two-direction claim grades
    nothing at all. Neither mistake can raise on its own, so the precondition is
    asserted here rather than left to each caller to remember. Existing opposite-
    root markers are refused too: otherwise a stale file could make a wrong cwd
    satisfy both probes.
    """
    assert repo_root.resolve() != project.resolve(), (
        "plant_root_markers needs two DIFFERENT roots: with the collapsed `project` "
        "fixture both markers land in one tree and the two-direction probe grades "
        "nothing. Build the divergent fixture first (nested_repo_root_paths, or a "
        "write_repo_root_override code root)."
    )
    assert not (project / MARKER_IN_REPO_ROOT).exists(), (
        f"stale {MARKER_IN_REPO_ROOT} in project would make the repo-root probe "
        "pass from the wrong cwd"
    )
    assert not (repo_root / MARKER_IN_PROJECT).exists(), (
        f"stale {MARKER_IN_PROJECT} in repo_root would make the project-root probe "
        "pass from the wrong cwd"
    )
    (repo_root / MARKER_IN_REPO_ROOT).write_text("x\n", encoding="utf-8")
    (project / MARKER_IN_PROJECT).write_text("x\n", encoding="utf-8")


# The config file every divergent-roots row overrides, and the artifact-path body
# `install_bmad_config` and `write_repo_root_override` both write. One text, so a
# change to the artifact keys cannot reach the plain config and skip the override
# one (or the reverse) — the two would then differ in a way no row asserts.
BMAD_CONFIG_REL = Path("_bmad") / "bmm" / "config.yaml"
_ARTIFACT_PATH_KEYS = (
    "implementation_artifacts: '{project-root}/_bmad-output/implementation-artifacts'\n"
    "planning_artifacts: '{project-root}/_bmad-output/planning-artifacts'\n"
)


def write_repo_root_override(paths: ProjectPaths, code_root: Path) -> None:
    """Rewrite `_bmad/bmm/config.yaml` with a `repo_root:` pointing at `code_root`.

    The divergent-roots config: a `repo_root:` key, supported beside
    `isolation = "none"` for any `code_root` and beside `isolation = "worktree"` only
    when `code_root` contains the project (`bmadconfig.worktree_isolation_conflict`
    refuses a disjoint one, DW-379). Overwrites rather than appends, so it is exact
    whether or not `install_bmad_config` ran first.

    `code_root` need not be a git checkout, and several rows deliberately pass a
    plain directory or a missing one.
    """
    assert code_root.is_absolute(), (
        "write_repo_root_override requires an absolute code_root: bmadconfig "
        "resolves relative configured paths against the process cwd, not the project"
    )
    config = paths.project / BMAD_CONFIG_REL
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        _ARTIFACT_PATH_KEYS
        + f"repo_root: {json.dumps(code_root.as_posix(), ensure_ascii=False)}\n",
        encoding="utf-8",
    )


NESTED_SUBDIR = "app"


def nested_repo_root_paths(paths: ProjectPaths) -> ProjectPaths:
    """The MONOREPO shape of the override: `repo_root` an ANCESTOR of `project`.

    The BMAD project lives at ``<repo>/app`` inside a checkout whose root is the
    git root. The helper writes the same config shape production loads, then
    returns :func:`load_paths`' canonical snapshot rather than hand-building one.

    Why a second shape at all. `tests/test_verify.py::_repo_root_override` builds
    the SIBLING shape, where the artifact tree is disjoint from the code tree — so
    a code-root spelling collapses to ``()`` while a project-root spelling is a
    non-empty tail that matches nothing in the code tree. Both spellings therefore
    agree on the gate outcome and a wrong-but-plausible pathspec passes unnoticed.
    Nested, the wrong pathspec is not empty: resolved
    against the code root, ``_bmad-output/implementation-artifacts/spec-1-1-a.md``
    names the OUTER project's real artifact dir. That is the "not merely wrong, it
    is SILENTLY wrong" failure the production docstrings describe, and it is
    separable by VALUE.

    Seeds and COMMITS ``app/src.txt`` so `dev_effect` works unchanged — it
    reads `paths.project / "src.txt"` and `rev_parse_head(paths.project)`, and git
    resolves `.git` upward from the subdir. Committed rather than left untracked
    for the reason `plant_root_markers` gives: a session's edit to a TRACKED file
    is proof of work the attempt's baseline snapshot cannot absorb.

    Also writes ``app/.gitignore`` with all four entries `bmad-loop init` owns.
    Init writes that file next to the project it initializes, and the sandbox
    template's root-anchored entries do not match nested state — so without the
    nested file run state, caches, policy, and renderer output can show up as
    untracked work.

    The subdirectory is FIXED at `NESTED_SUBDIR` rather than a parameter because
    every consumer's assertions spell the ``app/`` prefix literally. A parameter
    would make a non-default argument redden those rows on a prefix mismatch instead
    of on the contract they grade.

    Refuses input it cannot honor. It commits unconditionally, so a second call on
    the same `paths` (or one whose subdir a caller pre-created) dies inside `git`
    with a raw ``CalledProcessError`` from ``git commit`` — "nothing to commit" —
    naming neither the helper nor the precondition. Both guards below fail with
    the precondition instead.
    """
    assert paths.project.resolve() == paths.repo_root.resolve(), (
        "nested_repo_root_paths builds the divergence; it cannot be applied to paths "
        "that already have one. Pass the plain `project` fixture."
    )
    repo_root = paths.project.resolve()
    staged = git(repo_root, "diff", "--cached", "--name-only")
    assert not staged, (
        "nested_repo_root_paths commits its seed files and requires an empty index; "
        f"already staged: {staged}"
    )
    project = repo_root / NESTED_SUBDIR
    assert not project.exists() and not project.is_symlink(), (
        f"{NESTED_SUBDIR}/ already exists or is a symlink under {repo_root}: this helper "
        "seeds and COMMITS it, so a second call (or a caller that pre-created it) would "
        "reach setup/commit with an opaque filesystem or git error."
    )
    output_folder = project / "_bmad-output"
    impl = output_folder / "implementation-artifacts"
    plan = output_folder / "planning-artifacts"
    impl.mkdir(parents=True, exist_ok=True)
    plan.mkdir(parents=True, exist_ok=True)
    (project / "src.txt").write_text("original\n", encoding="utf-8")
    (project / ".gitignore").write_text(
        "\n".join(
            (
                ".bmad-loop/runs/",
                ".bmad-loop/cache/",
                ".bmad-loop/policy.toml",
                "_bmad/render/",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    configured = ProjectPaths(
        project=project,
        implementation_artifacts=impl,
        planning_artifacts=plan,
        output_folder=output_folder,
        repo_root=repo_root,
    )
    write_repo_root_override(configured, repo_root)
    git(repo_root, "add", NESTED_SUBDIR)
    git(repo_root, "commit", "-q", "-m", f"seed the {NESTED_SUBDIR}/ project")
    return load_paths(project)


def session_checkout_root(paths: ProjectPaths, cwd: Path) -> Path:
    """The checkout root a session launched at ``cwd`` works in.

    Sessions run in the mount project (DW-484), which a nested `repo_root` puts at
    ``<checkout>/<offset>``; a fake session editing code or rebasing `paths` needs
    the checkout itself. Lexical: strips one parent per offset component, so it is
    ``cwd`` unchanged in the default config."""
    root = Path(cwd)
    for _ in paths.project.relative_to(paths.repo_root).parts:
        root = root.parent
    return root


OUTER_DECOY_LEDGER = b"# outer ledger\n"


def seed_outer_decoy_ledger(paths: ProjectPaths) -> tuple[Path, bytes]:
    """Seed the OUTER project's decoy ledger under `nested_repo_root_paths`' shape.

    The companion half of `nested_repo_root_paths`. Under the nested shape the
    ledger's project-relative tail (``_bmad-output/implementation-artifacts/
    deferred-work.md``) re-rooted at `repo_root` is *precisely* the real file a
    `project`-rooted pathspec silently names once git resolves it in the code tree
    — the "not merely wrong, it is SILENTLY wrong" failure the consumer rows grade.
    So the decoy is DERIVED from `paths.deferred_work`, never re-spelled: the
    helper's derivation and `engine._harvest_gate_exclude`'s rule move together if
    the artifact layout ever changes.

    Returns ``(path, bytes)`` rather than bare bytes because every consumer needs
    the path too — for `is_file`/`resolve` claims and for its own `git add` seed
    list — and a bytes-only return would leave each row re-deriving the identity by
    hand, which is the duplication this helper exists to remove.

    SEEDS ONLY: it writes the file and stops — it never stages, commits, or touches
    the decoy again. The consumer rows turn on the decoy being left ALONE afterwards,
    and whether it ends up tracked is each row's own premise to establish and to
    pin, not something this helper may decide on their behalf.

    The content is fixed and the path always derives from `paths`; neither is an
    additional helper argument. Consumers share that seed while the decoy's location
    follows the artifact layout.

    Refuses input it cannot honor, and BOTH refused shapes fail silently rather than
    loudly — which is why they are asserted rather than left to fall over on their
    own. On COLLAPSED paths (``project == repo_root``, the plain `project` fixture)
    the "decoy" would BE `paths.deferred_work`, so the helper would overwrite the
    very ledger the consumer rows exclude. On DISJOINT paths (`repo_root` not an
    ancestor of `project`, the sibling shape) nothing raises either: both operands of
    ``paths.deferred_work.relative_to(paths.project)`` are independent of `repo_root`,
    so the tail still resolves and the helper would happily seed a file into a tree
    that has no outer project at all — a decoy no pathspec spelling can name, making
    the consumer's claim vacuous instead of false. A decoy already on disk is refused
    rather than overwritten: the consumer rows create it deliberately so the claim is
    graded by value, and silently absorbing an inherited one would turn that premise
    into a setup accident. All three guards fail before anything is written.
    """
    assert paths.project != paths.repo_root and paths.project.is_relative_to(paths.repo_root), (
        "seed_outer_decoy_ledger needs the NESTED shape from `nested_repo_root_paths`: "
        "`repo_root` a strict ancestor of `project`. Collapsed roots would make the "
        "'decoy' the ledger itself, and disjoint roots have no outer ledger at all."
    )
    decoy = paths.repo_root / paths.deferred_work.relative_to(paths.project)
    decoy.parent.mkdir(parents=True, exist_ok=True)
    assert not decoy.exists(), (
        "this row creates the outer ledger deliberately so the 'silently wrong' "
        "claim is graded by value; inheriting one from the sandbox template would "
        "make that premise a setup accident"
    )
    decoy.write_bytes(OUTER_DECOY_LEDGER)
    return decoy, OUTER_DECOY_LEDGER


UNRESOLVABLE = "stubbed: the provider is registered but not serving"

# The two `ValueError`-family faults `Path.resolve()` raises on CPython 3.11-3.14 POSIX
# (DW-275), spelled once for the three publisher rows that drive them through
# `refuse_to_resolve(..., error=)`: an embedded NUL in the path raises `ValueError`
# with CPython's own `lstat: embedded null character in path` wording (3.12+; 3.11
# says `embedded null byte`), and a lone surrogate OUTSIDE the `surrogateescape`
# range (`\ud800`; a `\udcff` round-trips through `os.fsencode` and does not raise)
# raises `UnicodeEncodeError`, a `ValueError` subclass, which `refuse_to_resolve`
# reconstructs faithfully from its five args. INJECTED rather than driven with a
# real path because `ntpath.realpath` tolerates a NUL, so a real NUL path is not a
# cross-platform driver at the publisher. `Path.stat()` bottoms out in the same
# `os.stat` and raises the same two, so the observation-arm rows that grade the
# `stat` + `S_ISREG` presence probe (DW-266/267) drive them through
# `fault_metadata_probe(..., "stat", error=)`; a real lone surrogate is not a
# cross-platform driver there either (the Windows W-API accepts it).
NUL_PATH_RESOLVE_FAULTS = [
    pytest.param(ValueError("lstat: embedded null character in path"), id="nul"),
    pytest.param(
        UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
        id="lone-surrogate",
    ),
]


def refuse_to_resolve(monkeypatch, *targets: Path, error: Exception | None = None) -> None:
    """Make ``Path.resolve()`` fail for exactly ``targets``.

    By DEFAULT it raises WinError 64 — the answer a registered-but-not-serving WSL UNC
    provider gives (#529/#536), and one CPython's non-strict ``ntpath`` allow-list does
    not absorb, so ``resolve()`` fails outright instead of degrading to its own lexical
    walk. That is the #552 condition, and it is what every call site written before
    DW-195 means; the keyword is optional precisely so none of them had to be edited.

    ``error`` supplies a DIFFERENT resolve fault instead. A resolve can fail in more than
    one exception class — POSIX ``Path.resolve()`` raises ``RuntimeError`` on a symlink
    loop, not ``OSError`` — and a caller grading a handler that catches several classes
    needs to drive each class separately. Passing the exception here rather than
    hand-rolling a second local ``Path.resolve`` stub keeps one shared fault seam: a
    private stub beside this helper is the hand-rolled duplicate these conversions remove.

    ``Exception``, not ``BaseException``: no production handler catches
    ``KeyboardInterrupt``/``SystemExit``/``GeneratorExit``, so a per-class ablation driven
    with one of those would be vacuous by construction — the arm under test could be
    deleted and the row would still red.

    The exception is RE-CONSTRUCTED from its class and args on every matching resolve
    rather than re-raised as one object. With ~43 call sites this is a shared seam, and a
    consumer that resolves the same target twice would otherwise accumulate
    ``__traceback__`` frames and ``__context__`` chaining on a single instance, so the
    second fault would carry the first one's frames. The class must therefore accept its
    own ``args`` back, which every plain ``Exception(message)`` does.

    Scoped to named paths on purpose: a blanket stub would break every unrelated
    resolve in the process, and a row asserting "the command survived" would then pass
    for a reason that has nothing to do with the guard under test. Also clears the
    one-note-per-process dedupe set, so a row can assert on a note a previous test in
    the same session would otherwise have consumed."""
    real = Path.resolve
    wanted = {str(t) for t in targets}

    def stub(self, strict: bool = False):
        if str(self) in wanted:
            if error is None:
                raise OSError(0, UNRESOLVABLE, None, 64)
            raise type(error)(*error.args)  # fresh per raise — see the docstring
        return real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", stub)
    monkeypatch.setattr(platform_util, "_LEXICAL_FALLBACK_NOTED", set())


def install_bmad_config(paths: ProjectPaths) -> None:
    """Write the _bmad/bmm/config.yaml that bmadconfig.load_paths resolves."""
    cfg = paths.project / BMAD_CONFIG_REL
    cfg.parent.mkdir(parents=True)
    cfg.write_text(_ARTIFACT_PATH_KEYS)


# The #769 layout: what BMAD-METHOD v6.12.0's installer writes with no legacy
# `_bmad/bmm/config.yaml` beside it. Derived from the source at tag v6.12.0 —
# `tools/installer/core/manifest-generator.js` `writeCentralConfig` (team-scope
# answers to `[core]` / `[modules.<code>]` in config.toml, user-scope ones to
# config.user.toml, `[agents.<code>]` always team) and `ensureCustomConfigStubs`
# (comment-only custom layers); keys and `{project-root}/{value}` results from
# `src/core-skills/module.yaml` and `src/bmm-skills/module.yaml` at their defaults.
# Not captured from a live `bmad setup` — none can run here.
CENTRAL_TEAM_CONFIG = """\
[core]
project_name = "sandbox"
document_output_language = "English"
output_folder = "{project-root}/_bmad-output"

[modules.bmm]
planning_artifacts = "{project-root}/_bmad-output/planning-artifacts"
implementation_artifacts = "{project-root}/_bmad-output/implementation-artifacts"
project_knowledge = "{project-root}/docs"

[agents.bmad-agent-dev]
module = "bmm"
team = "software-development"
name = "Amelia"
title = "Senior Software Engineer"
"""
CENTRAL_USER_CONFIG = """\
[core]
user_name = "BMad"
communication_language = "English"

[modules.bmm]
user_skill_level = "intermediate"
"""
CENTRAL_CUSTOM_STUB = "# Team / enterprise overrides for _bmad/config.toml.\n"
CENTRAL_CUSTOM_USER_STUB = "# Personal overrides for _bmad/config.toml.\n"


def install_bmad_central_config(paths: ProjectPaths) -> None:
    """Write the TOML-only four-layer layout (#769) and no `_bmad/bmm/config.yaml`."""
    bmad = paths.project / "_bmad"
    (bmad / "custom").mkdir(parents=True, exist_ok=True)
    (bmad / "config.toml").write_text(CENTRAL_TEAM_CONFIG, encoding="utf-8")
    (bmad / "config.user.toml").write_text(CENTRAL_USER_CONFIG, encoding="utf-8")
    (bmad / "custom" / "config.toml").write_text(CENTRAL_CUSTOM_STUB, encoding="utf-8")
    (bmad / "custom" / "config.user.toml").write_text(CENTRAL_CUSTOM_USER_STUB, encoding="utf-8")


# BMAD-METHOD v7: the initiative ticket tree. `tests/fixtures/bmad_v7` holds upstream's
# `tickets.py` and `config_utils.py` byte-for-byte at the commit `PIN.toml` names, so
# every v7 sandbox runs the real script with no network and no `uv`. The layout below
# is what upstream's `bmad setup` writes (`skills/bmad/assets/config.template.toml`,
# `skills/bmad/references/initiative.md`) and what `tickets.py` reads: the three
# config layers via `_bmad/scripts/config_utils.py`, `[core] active_initiative` in the
# personal (gitignored) layer, and `{output_folder}/{initiative}/` as the tree.
V7_FIXTURE = Path(__file__).parent / "fixtures" / "bmad_v7"
V7_TICKETS_REL = Path("_bmad") / "method" / "scripts" / "tickets.py"
V7_CONFIG_UTILS_REL = Path("_bmad") / "scripts" / "config_utils.py"
V7_USER_CONFIG_REL = Path("_bmad") / "custom" / "config.user.toml"
V7_STORE_CONFIG_REL = Path("_bmad") / "custom" / "ticketing-store-config.toml"
V7_DEFAULT_INITIATIVE = "initiative-demo"


@dataclass(frozen=True)
class EntrySpec:
    """One `[[entry]]` of an epic's `tickets.toml`. ``after`` holds upstream refs: a
    bare int is a sibling id, ``"E.M"`` another epic's entry, ``"epic-<x>"`` a whole
    epic. ``refine=None`` leaves the key out (upstream then refines bugs only).
    ``refined=True`` also writes the pulled leaf file with ``refined: true``, the only
    way upstream ever reports a ticket as refined. ``v6_key`` is the old sprint key
    the v6→v7 migration records on the entry; None leaves the key out."""

    id: int
    title: str
    type: str = "story"
    after: tuple[int | str, ...] = ()
    hitl: bool = False
    refine: bool | None = None
    refined: bool = False
    plan_checkpoint: bool = False
    done_checkpoint: bool = False
    v6_key: str | None = None


@dataclass(frozen=True)
class EpicSpec:
    """One epic folder. ``slug`` is the folder name (``epic-<x>``), which is also
    upstream's `[[epic]] slug`. ``gated_by`` names epic slugs that must be closed
    (`status: done` in their epic file) first: it is written as the epic file's
    `after:`, the only epic gate `next` enforces, plus the advisory initiative-level
    `after` that keeps `unpinned_after` empty."""

    id: int
    slug: str
    title: str
    entries: tuple[EntrySpec, ...]
    gated_by: tuple[str, ...] = ()
    status: str = "in-progress"


@dataclass(frozen=True)
class V7Layout:
    project: Path
    initiative: str
    output_folder: Path
    initiative_folder: Path
    tickets_script: Path
    store: str


# 2 epics x 2 entries, one of each kind a tickets run treats differently, in build
# order: 1.1 is the only ready ticket (an unrefined plan_checkpoint, so two legs, and
# a done_checkpoint); 1.2 waits on 1.1 and is hitl; epic 2 is gated on epic 1's
# closure; 2.1 is a refined plan_checkpoint; 2.2 is a bug, so it needs refinement.
DEFAULT_TREE: tuple[EpicSpec, ...] = (
    EpicSpec(
        1,
        "epic-cart",
        "Cart",
        (
            EntrySpec(1, "Cart model", plan_checkpoint=True, done_checkpoint=True),
            EntrySpec(2, "Cart rules", after=(1,), hitl=True),
        ),
    ),
    EpicSpec(
        2,
        "epic-checkout",
        "Checkout",
        (
            EntrySpec(1, "Checkout form", plan_checkpoint=True, refined=True),
            EntrySpec(2, "Checkout crash", type="bug", after=(1,)),
        ),
        gated_by=("epic-cart",),
    ),
)


def v7_layout(
    root: Path,
    *,
    initiative: str = V7_DEFAULT_INITIATIVE,
    output_folder: str = "_bmad-output",
    store: str = "repo",
) -> V7Layout:
    """The paths `install_bmad_v7` writes under ``root``, computed without touching disk."""
    out = Path(output_folder) if Path(output_folder).is_absolute() else root / output_folder
    return V7Layout(
        project=root,
        initiative=initiative,
        output_folder=out,
        initiative_folder=out / initiative,
        tickets_script=root / V7_TICKETS_REL,
        store=store,
    )


def install_bmad_v7(
    root: Path,
    *,
    initiative: str = V7_DEFAULT_INITIATIVE,
    output_folder: str = "_bmad-output",
    store: str = "repo",
    bmod_version: str = "7.0.0",
    skill_tree: str = ".claude/skills",
) -> V7Layout:
    """Install a v7 project under ``root``: the config layers, the vendored scripts at
    their installed paths, the `bmod-method` module record and the store config, plus
    an empty initiative folder. No tree: `write_ticket_tree` writes that."""
    layout = v7_layout(root, initiative=initiative, output_folder=output_folder, store=store)
    bmad = root / "_bmad"
    (bmad / "custom").mkdir(parents=True, exist_ok=True)
    folder = (
        output_folder if Path(output_folder).is_absolute() else f"{{project-root}}/{output_folder}"
    )
    (bmad / "config.toml").write_text(
        f"[core]\nproject_name = {json.dumps(root.name)}\noutput_folder = {json.dumps(folder)}\n",
        encoding="utf-8",
    )
    (bmad / "custom" / "config.toml").write_text(CENTRAL_CUSTOM_STUB, encoding="utf-8")
    (root / V7_USER_CONFIG_REL).write_text(
        f"[core]\nactive_initiative = {json.dumps(initiative)}\n", encoding="utf-8"
    )
    (root / V7_STORE_CONFIG_REL).write_text(
        f"[tickets]\nstore = {json.dumps(store)}\n", encoding="utf-8"
    )
    for rel, name in ((V7_CONFIG_UTILS_REL, "config_utils.py"), (V7_TICKETS_REL, "tickets.py")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(V7_FIXTURE / name, root / rel)
    record = root / skill_tree / "bmod-method" / "bmod.toml"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        "[bmod]\n"
        'code = "method"\n'
        f"version = {json.dumps(bmod_version)}\n"
        'update_source = "github:bmad-code-org/BMAD-METHOD/skills"\n'
        'skills = ["bmad-build-auto", "bmad-agent-po"]\n',
        encoding="utf-8",
    )
    layout.initiative_folder.mkdir(parents=True, exist_ok=True)
    return layout


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"no TOML rendering for {value!r}")


def _frontmatter_value(value: object) -> str:
    """A value as upstream's frontmatter parser reads it: inline lists, bare
    true/false and ints, and plain text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(str(v) for v in value) + "]"
    return str(value)


def _frontmatter(fields: dict[str, object], body: str) -> str:
    lines = "".join(f"{k}: {_frontmatter_value(v)}\n" for k, v in fields.items())
    return f"---\n{lines}---\n\n{body}"


def ticket_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def _breakdown(container: Path, *, flat: bool) -> Path:
    """Where ``container``'s `tickets.toml`, epic folders, leaves and plans go: its
    `tickets/` folder, or the container itself in the preview layout (``flat``)."""
    return container if flat else container / ticketlayout.TICKETS


def write_ticket_tree(
    layout: V7Layout, epics: tuple[EpicSpec, ...] | list[EpicSpec], *, flat: bool = False
) -> None:
    """Hand-write the initiative's breakdown in upstream's `tickets/` layout: the
    initiative's own frontmatter file, `tickets/tickets.toml` with the `[[epic]]` table
    in build order, and per epic `tickets/<epic>/` holding its `<epic>.md` and its own
    `tickets/` folder with `tickets.toml` (plus a pulled leaf file for every
    ``refined`` entry). ``flat`` writes the "7 preview" layout instead, every
    breakdown beside its container's file, which only a preview-era script reads: keep
    it to reader tests that never spawn the vendored script. Plans are separate:
    `write_plan`."""
    folder = layout.initiative_folder
    breakdown = _breakdown(folder, flat=flat)
    breakdown.mkdir(parents=True, exist_ok=True)
    (folder / f"{layout.initiative}.md").write_text(
        _frontmatter(
            {"type": "initiative", "title": layout.initiative, "parent": "none"},
            f"# {layout.initiative}\n",
        ),
        encoding="utf-8",
    )
    ids = {epic.slug: epic.id for epic in epics}
    table = []
    for epic in epics:
        block = f"[[epic]]\nid = {epic.id}\nslug = {json.dumps(epic.slug)}\n"
        if epic.gated_by:
            gates = ", ".join(
                f"{{ epic = {ids[g]}, needs = {json.dumps(f'{g} closed')} }}" for g in epic.gated_by
            )
            block += f"after = [{gates}]\n"
        table.append(block)
    (breakdown / ticketlayout.BREAKDOWN).write_text("\n".join(table), encoding="utf-8")
    for epic in epics:
        epic_dir = breakdown / epic.slug
        leaves = _breakdown(epic_dir, flat=flat)
        leaves.mkdir(parents=True, exist_ok=True)
        fields: dict[str, object] = {"type": "epic", "title": epic.title, "status": epic.status}
        if epic.gated_by:
            fields["after"] = list(epic.gated_by)
        (epic_dir / f"{epic.slug}.md").write_text(
            _frontmatter(fields, f"# {epic.title}\n"), encoding="utf-8"
        )
        entries = []
        for e in epic.entries:
            block = (
                f"[[entry]]\nid = {e.id}\ntype = {json.dumps(e.type)}\n"
                f"title = {json.dumps(e.title, ensure_ascii=False)}\n"
            )
            if e.after:
                block += f"after = {_toml_value(e.after)}\n"
            for key in ("hitl", "plan_checkpoint", "done_checkpoint"):
                if getattr(e, key):
                    block += f"{key} = true\n"
            if e.refine is not None:
                block += f"refine = {_toml_value(e.refine)}\n"
            if e.v6_key is not None:
                block += f"v6_key = {json.dumps(e.v6_key)}\n"
            entries.append(block)
            if e.refined:
                (leaves / f"{e.type}-{ticket_slug(e.title)}.md").write_text(
                    _frontmatter(
                        {
                            "id": e.id,
                            "type": e.type,
                            "title": json.dumps(e.title, ensure_ascii=False),
                            "parent": epic.slug,
                            "after": list(e.after),
                            "refined": True,
                            "hitl": e.hitl,
                        },
                        f"# {e.title}\n",
                    ),
                    encoding="utf-8",
                )
        (leaves / ticketlayout.BREAKDOWN).write_text("\n".join(entries), encoding="utf-8")


def write_plan(
    layout: V7Layout,
    epic_slug: str,
    stem: str,
    ticket: int | str,
    status: str,
    *,
    flat: bool = False,
    **fm: object,
) -> Path:
    """Write ``tickets/<epic>/tickets/<stem>.md`` under the initiative (``<epic>/<stem>.md``
    when ``flat``, as `write_ticket_tree`), a build plan for entry ``ticket``, with
    frontmatter `ticket` and `status` plus ``fm``. Upstream names plans
    ``<type>-<title slug>-plan.md``; pass that stem to look like a real build."""
    epic_dir = _breakdown(layout.initiative_folder, flat=flat) / epic_slug
    path = _breakdown(epic_dir, flat=flat) / f"{stem}.md"
    fields: dict[str, object] = {"ticket": ticket, "status": status, **fm}
    path.write_text(_frontmatter(fields, f"# {stem}\n"), encoding="utf-8")
    return path


def run_tickets(layout: V7Layout, *argv: str, rc: int = 0) -> dict[str, object]:
    """Run the sandbox's installed `tickets.py` the way bmad-loop will (isolated, no
    bytecode, UTF-8 mode) and return its JSON document: stdout on rc 0, stderr
    otherwise. Every call is a real spawn: count it against the calling file's
    real-spawn budget."""
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(layout.tickets_script),
            "--project-root",
            str(layout.project),
            *argv,
        ],
        cwd=layout.project,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == rc, f"tickets.py {argv}: rc {proc.returncode}\n{proc.stderr}"
    doc = json.loads(proc.stdout if rc == 0 else proc.stderr)
    assert isinstance(doc, dict)
    return doc


# ---- FakeTicketTree: the in-memory `tickettree.TicketTreeLike` engine tests inject.

_FAKE_STATE_OF = {
    "": "planned",
    "draft": "backlog",
    "ready-for-dev": "backlog",
    "in-progress": "in-progress",
    "blocked": "in-progress",
    "in-review": "review",
    "built": "review",
    "done": "done",
    "dropped": "dropped",
    # a build session's own park token: upstream reads it as an unknown status (a
    # `problems` row) and forces the ticket to blocked, which `state` derives as
    # in-progress. The fake's `mark` still decides on it natively, as the real
    # chokepoint reads the plan's own `status`.
    "awaiting-operator": "in-progress",
}


def ticket_row(
    ref: str, *, epic: str = "epic-cart", status: str = "", **fields: object
) -> TicketRow:
    """A `TicketRow` with upstream-shaped defaults: ``ref`` ``"E.M"`` gives id
    ``M``, the title is derived from the ref, and ``state`` follows ``status``
    (``planned`` with no plan). Any field can be overridden."""
    _, _, n = ref.rpartition(".")
    base: dict[str, object] = {
        "ref": ref,
        "epic": epic,
        "id": n or ref,
        "file": None,
        "type": "story",
        "tracker_id": "",
        "title": f"Ticket {ref}",
        "status": status,
        "tracker_status": "",
        "state": _FAKE_STATE_OF[status],
        "assignee": "",
        "hitl": False,
        "risk": "",
        "refine": False,
        "refined": False,
        "blocked_at": "",
        "blocked_reason": "",
        "after": (),
        "gated_by": (),
        "waiting_on": (),
        "unknown": "",
        "plan_checkpoint": False,
        "done_checkpoint": False,
        "drift": False,
        "blocks": (),
    }
    base.update(fields)
    return TicketRow(**base)  # type: ignore[arg-type]


@dataclass(frozen=True)
class FakeMark:
    """One `FakeTicketTree.mark` call the transition table let through, as
    recorded (``outcome`` is ``written`` or ``noop``)."""

    ref: str
    target: str
    reason: str
    expected_plan: Path | None
    blocked: str | None
    outcome: str = "written"


class FakeTicketTree:
    """An in-memory `tickettree.TicketTreeLike`: canned views, find results keyed
    by ref, recorded calls and marks, and configurable faults — so engine tests
    never spawn `tickets.py`.

    Build it with `from_rows` (groups as `next` would print them; `status` lists
    every row; `find` answers each row's ref with a plan path under
    ``project_root/_bmad-output/<initiative>/<epic>/``), or pass views directly.
    ``faults[verb]`` (``"next"``, ``"status"``, ``"find"``, ``"capability"``,
    ``"mark"``, ``"discard"``, ``"restore"``) is raised on every call of that
    verb until removed. Writes run the real `statemachine.check_plan_transition`
    on the row's status (a row with status ``""`` has no plan), so an engine test
    sees the same refusals and no-ops as the real chokepoint. With a
    ``pinned_initiative``, set ``live_initiative`` to simulate the operator
    switching initiatives: every tree read then raises `TicketsPinMismatch`
    before recording a call, as the real tree refuses before spawning."""

    def __init__(
        self,
        project_root: Path = Path("."),
        *,
        next_view: NextView | None = None,
        status_view: StatusView | None = None,
        finds: dict[str, FindResult] | None = None,
        capability: Capability | None = None,
        pinned_initiative: str | None = None,
    ) -> None:
        self._project_root = Path(project_root)
        self._pinned_initiative = pinned_initiative
        self.live_initiative: str | None = pinned_initiative
        self.next_view = next_view or fake_next_view()
        self.status_view = status_view or fake_status_view(())
        self.finds: dict[str, FindResult] = dict(finds or {})
        self.cap = capability or Capability(
            verbs=frozenset({"next", "status", "find", "pull", "mark", "mirror"}),
            statuses=frozenset(ticketmodel.PLAN_STATUSES),
            requires_python=">=3.11",
        )
        self.faults: dict[str, Exception] = {}
        self.calls: list[tuple[str, ...]] = []
        self.marks: list[FakeMark] = []
        self.discards: list[str] = []
        self.restores: list[tuple[Path, bytes | None]] = []

    @classmethod
    def from_rows(
        cls,
        project_root: Path = Path("."),
        *,
        initiative: str = V7_DEFAULT_INITIATIVE,
        ready_to_refine: tuple[TicketRow, ...] = (),
        ready_to_start: tuple[TicketRow, ...] = (),
        in_progress: tuple[TicketRow, ...] = (),
        blocked: tuple[TicketRow, ...] = (),
        others: tuple[TicketRow, ...] = (),
        pinned_initiative: str | None = None,
    ) -> FakeTicketTree:
        """``others`` are rows `next` does not list (done, dropped) but `status`
        and `find` do."""
        project_root = Path(project_root)
        rows = (*ready_to_refine, *ready_to_start, *in_progress, *blocked, *others)
        folder = project_root / "_bmad-output" / initiative
        return cls(
            project_root,
            next_view=fake_next_view(
                folder=initiative,
                ready_to_refine=ready_to_refine,
                ready_to_start=ready_to_start,
                in_progress=in_progress,
                blocked=blocked,
            ),
            status_view=fake_status_view(rows, folder=initiative),
            finds={r.ref: fake_find(r, folder / r.epic) for r in rows if r.ref is not None},
            pinned_initiative=pinned_initiative,
        )

    @property
    def project_root(self) -> Path:
        return self._project_root

    @property
    def pinned_initiative(self) -> str | None:
        return self._pinned_initiative

    def _enter(self, verb: str, *args: str, tree: bool = True) -> None:
        if (
            tree
            and self._pinned_initiative is not None
            and self.live_initiative != self._pinned_initiative
        ):
            raise TicketsPinMismatch(self._pinned_initiative, self.live_initiative)
        self.calls.append((verb, *args))
        fault = self.faults.get(verb)
        if fault is not None:
            raise fault

    def capability(self) -> Capability:
        self._enter("capability", tree=False)
        return self.cap

    def next(self) -> NextView:
        self._enter("next")
        return self.next_view

    def status(self, folder: Path | None = None) -> StatusView:
        self._enter("status", *(() if folder is None else (str(folder),)))
        return self.status_view

    def find(self, ref: str) -> FindResult:
        self._enter("find", ref)
        try:
            return self.finds[ref]
        except KeyError:
            raise TicketsNoMatch(f"no ticket matches {ref!r}") from None

    def _write_target(self, ref: str, expected_plan: Path | None) -> FindResult:
        found = self.find(ref)
        self.calls.pop()  # the inner find is not a call of its own
        if expected_plan is not None and Path(found.plan) != Path(expected_plan):
            raise TicketsPlanMismatch(
                f"{ref}: find names plan {found.plan}, expected {expected_plan}"
            )
        return found

    def mark(
        self,
        ref: str,
        target: str,
        *,
        reason: str,
        expected_plan: Path | None = None,
        blocked: str | None = None,
        journal: Journal | None = None,
    ) -> PlanMark:
        """Decide the mark with the real transition table, record it, and reflect
        a write in `find` (status, blocked fields). ``expected_plan`` None skips
        the cross-check; a ``journal`` gets the real chokepoint's ``ticket-mark``."""
        self._enter("mark", ref, target)
        found = self._write_target(ref, expected_plan)
        row = found.row
        try:
            write = check_plan_transition(
                ref,
                row.status,
                target,
                reason,  # type: ignore[arg-type]
                has_plan=row.status != "",
                blocked_reason=row.blocked_reason,
                blocked=blocked,
                blocked_at=row.blocked_at,
            )
        except PlanTransitionRefused as e:
            raise TicketsTransitionRefused(e.ref, e.current, e.target, e.reason, e.why) from e
        outcome = "written" if write else "noop"
        self.marks.append(FakeMark(ref, target, reason, expected_plan, blocked, outcome))
        if write:
            row = dataclasses.replace(
                row,
                status=target,
                state=_FAKE_STATE_OF[target],
                blocked_at="2026-01-01" if blocked is not None else "",
                blocked_reason=blocked or "",
            )
            self.finds[ref] = dataclasses.replace(found, row=row)
        if journal is not None:
            journal.append(
                "ticket-mark",
                ref=ref,
                reason=reason,
                before=found.row.status,
                after=row.status,
                outcome=outcome,
                created=False,
                plan=found.plan,
            )
        return PlanMark(ref, Path(found.plan), found.row.status, row.status, outcome)

    def discard_unbuilt_plan(
        self, ref: str, expected_plan: Path | None = None, journal: Journal | None = None
    ) -> PlanMark:
        """Record the discard and reset the row to "no plan" (the fake has no
        plan bodies, so every plan counts as frontmatter-only)."""
        self._enter("discard", ref)
        found = self._write_target(ref, expected_plan)
        before = found.row.status
        if before == "":
            return PlanMark(ref, Path(found.plan), "", "", "noop")
        try:
            check_plan_transition(
                ref,
                before,
                "ready-for-dev",
                "rollback",
                has_plan=True,
                blocked_reason=found.row.blocked_reason,
            )
        except PlanTransitionRefused as e:
            raise TicketsTransitionRefused(e.ref, e.current, "", e.reason, e.why) from e
        self.discards.append(ref)
        row = dataclasses.replace(found.row, status="", state="planned")
        self.finds[ref] = dataclasses.replace(found, row=row)
        return PlanMark(ref, Path(found.plan), before, "", "discarded")

    def restore_preimage(
        self, plan: Path, data: bytes | None, journal: Journal | None = None
    ) -> None:
        """Record the restore; the fake does not touch disk."""
        self._enter("restore", str(plan), tree=False)
        self.restores.append((Path(plan), data))


def fake_next_view(
    *,
    store: str = "repo",
    folder: str = V7_DEFAULT_INITIATIVE,
    ready_to_refine: tuple[TicketRow, ...] = (),
    ready_to_start: tuple[TicketRow, ...] = (),
    in_progress: tuple[TicketRow, ...] = (),
    blocked: tuple[TicketRow, ...] = (),
) -> NextView:
    return NextView(
        store=store,
        folder=folder,
        ready_to_refine=ready_to_refine,
        ready_to_start=ready_to_start,
        in_progress=in_progress,
        blocked=blocked,
        problems=(),
        unpinned_after=(),
        undeclared_after=(),
        order_conflict=(),
    )


def fake_status_view(
    tickets: tuple[TicketRow, ...],
    *,
    store: str = "repo",
    folder: str = V7_DEFAULT_INITIATIVE,
    epics: tuple[EpicRow, ...] = (),
) -> StatusView:
    counts: dict[str, int] = {"total": len(tickets)}
    for t in tickets:
        counts[t.state] = counts.get(t.state, 0) + 1
    return StatusView(
        store=store,
        folder=folder,
        tickets=tickets,
        counts=counts,
        epics=epics,
        next_id=None,
        longest_remaining_chain=(),
        problems=(),
    )


def fake_find(row: TicketRow, epic_dir: Path) -> FindResult:
    """`find`'s answer for ``row``: the plan where a build would write it
    (``<type>-<title slug>-plan.md`` in ``epic_dir``), the epic file beside it."""
    return FindResult(
        row=row,
        folder=row.epic,
        description="",
        verify="",
        references=(),
        notes=(),
        unknown=row.unknown,
        epic_file=str(epic_dir / f"{row.epic}.md"),
        story_file=str(epic_dir / row.file) if row.file else None,
        plan=str(epic_dir / f"{row.type}-{ticket_slug(row.title)}-plan.md"),
    )


def _write_skill_stubs(skills: Path, catalog: dict) -> None:
    """Stub every skill in `catalog` (an install.py {skill: marker_files} map) under
    `skills`. Reading the catalog instead of restating it means a newly required
    skill or marker file fails the scaffolds loudly rather than drifting."""
    for skill, markers in catalog.items():
        d = skills / skill
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
        for marker in markers:
            (d / marker).write_text("x\n", encoding="utf-8")


RENDERER_STUB_SKILL_MD = (
    "Run `uv run {project-root}/_bmad/scripts/render_skill.py` and follow its output.\n"
)
RENDERER_WORKFLOW_MD = "Read [[bmad-snapshot:step-04-review.md]] fully.\n"
RENDERER_SCRIPT_IMPORTING_SIBLING = "from config_utils import load_central_config\n"

# `validate --render-probe` fixtures: a stub whose fenced render command launches
# this interpreter, and fake renderers that record each execution to a marker file.
# The prose line also names render_skill.py, so a parser that took the first line
# anywhere (rather than the first FENCED line) would pick the wrong command.
_RENDER_PROBE_PREAMBLE = """\
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(args[args.index("--project-root") + 1])
skill = pathlib.Path(args[args.index("--skill") + 1])
pathlib.Path({marker!r}).write_text(json.dumps({{
    "root": str(root),
    "skill": str(skill),
    "cwd": os.getcwd(),
    "argv": args,
    "stale_render": (root / "_bmad" / "render").exists(),
    "skill_md": (skill / "SKILL.md").is_file(),
}}), encoding="utf-8")
"""
RENDER_PROBE_OK_BODY = """\
out = root / "_bmad" / "render" / skill.name / "workflow.md"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text("rendered\\n", encoding="utf-8")
print(f"read and follow {out}")
"""
RENDER_PROBE_HALT_BODY = """\
print(f"HALT: missing config value x under {root}")
sys.exit(1)
"""
RENDER_PROBE_TRACEBACK_BODY = 'raise RuntimeError("renderer exploded")\n'


def render_probe_stub_skill_md(launcher: str | None = None) -> str:
    """A renderer-stub SKILL.md shaped like upstream's, launching ``launcher``
    (default: this interpreter) on the project's render_skill.py."""
    import shlex

    if launcher is None:
        launcher = shlex.quote(Path(sys.executable).as_posix())
    return (
        "---\nname: bmad-build-auto\n---\n\n"
        "Run the `render_skill.py` command below exactly once:\n\n"
        "```bash\n"
        f'{launcher} "{{project-root}}/_bmad/scripts/render_skill.py" '
        '--project-root "{project-root}" --skill "{skill-root}"\n'
        "```\n"
    )


def install_render_probe_fixture(
    root: Path, marker: Path, body: str, tree: str = ".claude/skills"
) -> Path:
    """A renderer-stub dev primitive with a complete presence surface whose
    render_skill.py is a fake that writes ``marker`` whenever it executes.
    Returns the primitive's skill dir."""
    from bmad_loop.install import CENTRAL_CONFIG_REL, DEV_PRIMITIVE_NEW, RENDERER_SCRIPT_REL

    skills = install_build_auto_skill(root, tree, renderer_stub=True)
    primitive = skills / DEV_PRIMITIVE_NEW
    (primitive / "SKILL.md").write_text(render_probe_stub_skill_md(), encoding="utf-8")
    script = Path(root) / RENDERER_SCRIPT_REL
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(_RENDER_PROBE_PREAMBLE.format(marker=str(marker)) + body, encoding="utf-8")
    config = Path(root) / CENTRAL_CONFIG_REL
    config.write_text("[core]\nname = 'fixture'\n", encoding="utf-8")
    return primitive


def install_dev_base_skills(root: Path, tree: str = ".claude/skills", *, folder_id: bool) -> Path:
    """Lay down stubs of the upstream skills the orchestrator drives on every dev run
    (`install.DEV_BASE_SKILLS`: bmad-dev-auto + the review hunters) under
    ``root/tree``, so the run-start preflight (`install.missing_base_skills`) passes.

    ``folder_id`` also writes bmad-dev-auto's step-01 carrying the dispatch marker
    `install.missing_stories_support` content-probes for — stories mode needs a newer
    bmad-dev-auto than file existence alone can prove. Returns the skills tree root."""
    from bmad_loop.install import (
        DEV_BASE_SKILLS,
        STORIES_PROBE_FILE,
        STORIES_PROBE_SKILL,
        STORIES_PROBE_TEXT,
    )

    skills = Path(root) / tree
    _write_skill_stubs(skills, DEV_BASE_SKILLS)
    if folder_id:
        (skills / STORIES_PROBE_SKILL / STORIES_PROBE_FILE).write_text(
            f"This is a **{STORIES_PROBE_TEXT}** router.\n", encoding="utf-8"
        )
    return skills


def install_build_auto_skill(
    root: Path,
    tree: str = ".claude/skills",
    *,
    folder_id: bool = True,
    renderer_stub: bool = False,
) -> Path:
    """The post-rename twin of :func:`install_dev_base_skills`: lay down the NEW dev
    primitive (`install.DEV_PRIMITIVE_NEW`) plus the review hunters under ``root/tree``.

    Deliberately lays down ONE era. A test that wants both names on disk calls this
    *and* :func:`install_dev_base_skills`; a test that wants only the legacy era calls
    that one alone. (Note :func:`install_base_skills` lays down BOTH, because
    `BASE_SKILLS` is the copy-if-present worktree catalog and names both eras — so a
    scaffold built from it resolves to the new name.)

    ``folder_id`` writes the resolved primitive's step-01 carrying the dispatch marker
    `install.missing_stories_support` content-probes for, exactly as the legacy twin
    does — under `bmad-build-auto`, since that is the name that resolves here.

    ``renderer_stub`` changes only the installed primitive's content discriminator
    and adds a complete source graph. Project-global renderer files stay explicit in
    each test so every presence gate has an observable clearing leg."""
    from bmad_loop.install import (
        DEV_BASE_SKILLS,
        DEV_PRIMITIVE_LEGACY,
        DEV_PRIMITIVE_MARKERS,
        DEV_PRIMITIVE_NEW,
        STORIES_PROBE_FILE,
        STORIES_PROBE_TEXT,
    )

    # The hunters, read off the catalog rather than restated — but with the primitive
    # entry swapped for the new name, since DEV_BASE_SKILLS is keyed on the legacy one.
    hunters = {k: v for k, v in DEV_BASE_SKILLS.items() if k != DEV_PRIMITIVE_LEGACY}
    skills = Path(root) / tree
    _write_skill_stubs(skills, {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS, **hunters})
    primitive = skills / DEV_PRIMITIVE_NEW
    if renderer_stub:
        (primitive / "SKILL.md").write_text(RENDERER_STUB_SKILL_MD, encoding="utf-8")
        (primitive / "workflow.md").write_text(RENDERER_WORKFLOW_MD, encoding="utf-8")
    if folder_id:
        (primitive / STORIES_PROBE_FILE).write_text(
            f"This is a **{STORIES_PROBE_TEXT}** router.\n", encoding="utf-8"
        )
    return skills


def install_build_auto_v7_skill(
    root: Path, tree: str = ".claude/skills", *, tickets_route: bool = True
) -> Path:
    """The BMAD v7 `bmad-build-auto`: :func:`install_build_auto_skill` (so the base
    and stories probes pass too) with a step-01 that also resolves a ticket from the
    tree, carrying the marker `install.missing_tickets_support` content-probes for.
    ``tickets_route=False`` leaves the pre-v7 step-01, the stale install."""
    from bmad_loop.install import (
        DEV_PRIMITIVE_NEW,
        STORIES_PROBE_TEXT,
        TICKETS_PROBE_FILE,
        TICKETS_PROBE_TEXT,
    )

    skills = install_build_auto_skill(root, tree, folder_id=True)
    if tickets_route:
        (skills / DEV_PRIMITIVE_NEW / TICKETS_PROBE_FILE).write_text(
            f"This is a **{STORIES_PROBE_TEXT}** router.\n"
            f"Resolve a ticket with `uv run {{project-root}}/_bmad/{TICKETS_PROBE_TEXT} "
            "--project-root {project-root} find <ref>`.\n",
            encoding="utf-8",
        )
    return skills


def install_dev_shim(root: Path, tree: str = ".claude/skills", *, with_review: bool = True) -> Path:
    """Lay down ONLY the post-rename forwarding shim: a lone `bmad-dev-auto/SKILL.md`
    with no marker files and no new-name skill beside it.

    This is the install `bmad-loop validate` must REFUSE (`skills.base-shim`) rather
    than drive: the shim's customization-migration gate is interactive, so an
    unattended session dispatched into it HALTs having written nothing to disk.

    ``with_review`` also stubs the merged reviewer, which satisfies `_review_findings`'
    static fallback — so a shim test's findings are exactly the shim finding, and an
    assertion on their count is not silently counting absent review layers too."""
    from bmad_loop.install import DEV_PRIMITIVE_LEGACY, MERGED_REVIEW_SKILL

    skills = Path(root) / tree
    shim = skills / DEV_PRIMITIVE_LEGACY
    shim.mkdir(parents=True, exist_ok=True)
    (shim / "SKILL.md").write_text(f"# {DEV_PRIMITIVE_LEGACY}\n", encoding="utf-8")
    if with_review:
        _write_skill_stubs(skills, {MERGED_REVIEW_SKILL: ()})
    return skills


def install_base_skills(paths: ProjectPaths, trees=(".claude/skills", ".agents/skills")) -> None:
    """Stub every non-bundled upstream skill (`install.BASE_SKILLS` — a superset of
    DEV_BASE_SKILLS that also covers what a worktree mount must copy) in each of a
    sandbox project's active CLI skill trees. Sprint mode drives any dev primitive,
    so no folder+id probe is written.

    BASE_SKILLS names BOTH primitive eras, so this lays down both and the tree
    resolves to `bmad-build-auto`. For a single-era scaffold use
    :func:`install_dev_base_skills` (legacy) or :func:`install_build_auto_skill`.
    Each tree also gets a real copy of the bundled `bmad-loop-sweep`
    (:func:`install_sweep_skill`), as `bmad-loop init` would lay it down."""
    from bmad_loop.install import BASE_SKILLS

    for tree in trees:
        _write_skill_stubs(paths.project / tree, BASE_SKILLS)
        install_sweep_skill(paths.project, tree)


def install_sweep_skill(root: Path, tree: str = ".claude/skills") -> Path:
    """Copy the wheel's bundled `bmad-loop-sweep` into ``root/tree``, the way
    `bmad-loop init` lays it down, so the triage-tree preflight
    (`install.missing_sweep_skill`) passes for the right reason: the file set it
    requires is read from the same bundle, so a stub list here would drift the
    moment a mode file is added. Idempotent. Returns the skill directory."""
    from bmad_loop.install import SWEEP_SKILL, bundled_skill_files, skills_root

    src = skills_root().joinpath(SWEEP_SKILL)
    dst = Path(root) / tree / SWEEP_SKILL
    for rel in bundled_skill_files(SWEEP_SKILL):
        target = dst.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(src.joinpath(*rel.split("/")).read_bytes())
    return dst


def attach_profile(adapter, name: str = "claude", project: Path | None = None):
    """Give a scripted adapter the ``profile`` a real CLI adapter carries, so the
    seams that read ``adapter.profile.skill_tree`` — chiefly ``Engine._dev_skill``,
    which resolves the invoked dev-primitive NAME off disk — see a real skill tree.

    `MockAdapter` deliberately has no `profile` at all, and that is not an
    oversight to paper over globally: the profile-less shape IS the None-tree
    fallback path (legacy name), so it stays the default and gets pinned by its
    own test. Attach only where the resolved name is what's under test. Returns
    the adapter for chaining."""
    from bmad_loop.adapters.profile import get_profile

    adapter.profile = get_profile(name, project)
    return adapter


def fault_read_text(monkeypatch, target: Path) -> None:
    """Make exactly ``target``'s ``read_text`` raise PermissionError; every other
    path still reads normally. A selective monkeypatch rather than chmod: chmod is a
    no-op for root and carries no read bit on Windows, so the fault would silently
    not fire on half the CI matrix. ``read_bytes`` is untouched, so a test can still
    assert the faulted file's contents are unchanged."""
    real = Path.read_text

    def fake(self, *a, **kw):
        if self == target:
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", fake)


def fault_locked_ledger_read(
    monkeypatch, target: Path, operation: str, *, lock_target: Path | None = None
) -> bytes:
    """Refuse only the authoritative read inside the real ledger lock (DW-279).

    Earlier probes remain healthy. Each wrap is independently ablatable by
    selecting the stat or read_text rows. Return the target bytes that must survive.
    `lock_target` permits an archive sibling read under the main ledger lock.
    """
    from bmad_loop import deferredwork

    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text("# Deferred Work\n", encoding="utf-8")
    before = target.read_bytes()
    lock_target = target if lock_target is None else lock_target
    real_lock = deferredwork.ledger_lock
    real_read = getattr(Path, operation)

    def refuse(path, *args, **kwargs):
        if path == target:
            raise PermissionError(13, "Permission denied", str(target))
        return real_read(path, *args, **kwargs)

    @contextlib.contextmanager
    def locked(path):
        with real_lock(path):
            with monkeypatch.context() as patch:
                if path == lock_target:
                    patch.setattr(Path, operation, refuse)
                yield

    monkeypatch.setattr(deferredwork, "ledger_lock", locked)
    return before


def fault_metadata_probe(
    monkeypatch, target: Path, probe: str, *, error: Exception | None = None
) -> None:
    """Make exactly ``target``'s ``probe`` metadata call raise PermissionError; every
    other path still answers normally, and so does every other probe on ``target`` —
    with the ``stat`` family the documented exception, see its own paragraph below.

    ``error`` supplies a DIFFERENT fault instead, on the same terms as
    ``refuse_to_resolve(..., error=)``: RE-CONSTRUCTED from its class and args on
    every matching probe rather than re-raised as one object, so a consumer probing
    the target twice does not see the first raise's frames on the second. Its use
    is the ``ValueError`` family ``Path.stat`` raises for a path the OS cannot
    encode (:data:`NUL_PATH_RESOLVE_FAULTS`), which no ``PermissionError`` row can
    reach and no ``except OSError`` catches.

    ``probe`` is one of ``exists`` / ``is_file`` / ``is_symlink`` / ``stat`` /
    ``lstat`` — one probe at a time, which does NOT make one guard-per-probe
    ablatable: a caller may well take several inside a single ``try``, where one
    ``except`` covers the lot. What it buys is coverage of each ENTRY PATH into
    that one guard — each probe is reached only after the ones before it answered
    a particular way, so a row per probe proves every reachable arm is inside the
    guard rather than only the first.

    Selective monkeypatching rather than chmod, and here that is not merely the
    ``fault_read_text`` convention: chmod is a no-op for root, carries no read bit
    on Windows, and since Python 3.14 ``Path.is_file()`` suppresses OS errors
    internally, so a permission bit cannot raise out of that probe on Python 3.14.

    The point of the fault is that on Python 3.11–3.13 these calls do NOT swallow
    everything: they absorb only ``pathlib``'s ignored errnos
    (``ENOENT``/``ENOTDIR``/``EBADF``/``ELOOP``) and raise the rest, so ``EACCES``
    is a real answer a caller must handle.
    Python 3.14 suppresses all OS errors in them, so this helper INJECTS on every
    version the fault only the older ones raise on their own — which is the point:
    the handler under grade must exist for the versions that can reach it.

    ``stat`` and ``lstat`` are the exception to that whole paragraph, and ``stat``
    is why DW-221 moved the repair/write ledger reader onto it: neither suppresses
    ANYTHING on any interpreter — CPython's pathlib docs name ``stat`` as the probe
    that reports the error rather than answering False, which is exactly what
    ``is_file()`` stopped doing in 3.14 when its body became ``os.path.isfile``, and
    ``lstat`` is the same call declining to follow the last component. So a fault
    injected on either is not a simulation of an older runtime the way the other
    three are; it is the fault a real EACCES parent directory produces on 3.11
    through 3.14 alike. DW-239 moved ``verify.commit_paths``' presence probe onto
    ``lstat`` for exactly that reason, which is what makes that probe ablatable
    here at all — on ``exists``/``is_symlink`` a 3.14 run could not reach the
    handler under grade.

    On Python 3.11–3.13, ``exists()``, ``is_file()`` and ``is_dir()`` call
    ``self.stat()``, so this injection can affect sibling probes too. Their
    default Python 3.14 implementations instead delegate to ``os.path`` and
    bypass a ``Path.stat`` monkeypatch. A test simulating 3.14 suppression on an
    older interpreter must also pin ``Path.is_file`` to return ``False``; see
    ``test_read_for_write_propagates_a_refused_metadata_probe``."""
    real = getattr(Path, probe)

    def fake(self, *a, **kw):
        if self == target:
            if error is None:
                raise PermissionError(13, "Permission denied")
            raise type(error)(*error.args)  # fresh per raise — see the docstring
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, probe, fake)


def write_sprint(paths: ProjectPaths, statuses: dict[str, str]) -> None:
    doc = dict(SPRINT_TEMPLATE)
    doc["development_status"] = dict(statuses)
    paths.sprint_status.write_text(yaml.safe_dump(doc, sort_keys=False))


def set_sprint(paths: ProjectPaths, key: str, status: str) -> None:
    doc = yaml.safe_load(paths.sprint_status.read_text())
    doc["development_status"][key] = status
    paths.sprint_status.write_text(yaml.safe_dump(doc, sort_keys=False))


def render_deferred(items) -> str:
    """Render the post-#2640 ``deferred:`` frontmatter shape.

    Free-form values use the real YAML block scalars: ``>-`` for folded
    summary/location and ``|-`` for literal evidence. A non-dict list item and a
    dict missing ``summary`` intentionally remain expressible for malformed-item
    tests.
    """
    if not items:
        return "deferred: []\n"
    lines = ["deferred:"]
    for item in items:
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        rendered = False
        for key in ("summary", "evidence", "location", "severity"):
            if key not in item:
                continue
            lead = "    " if rendered else "  - "
            rendered = True
            value = str(item[key])
            if not value:
                lines.append(f"{lead}{key}: ''")
            elif key == "severity":
                lines.append(f"{lead}{key}: {value}")
            else:
                style = "|-" if key == "evidence" else ">-"
                lines.append(f"{lead}{key}: {style}")
                lines.extend(f"      {line}" for line in value.splitlines())
        if not rendered:
            lines.append("  - {}")
    return "\n".join(lines) + "\n"


# `write_spec`'s "this key is not present at all" marker. A plain `None` cannot
# serve: for `legacy_baseline` it means the YAML-null shape (a bare
# `baseline_commit:` line), which is a distinct case the reader must treat as
# absent WITHOUT turning it into the token "None" (#358).
class _Omit:
    """Type of :data:`OMIT`, so a parameter accepting the sentinel can still be
    annotated. A bare ``object()`` forced ``baseline: object``, which silently
    disabled checking for every ordinary caller passing a sha."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "OMIT"


OMIT = _Omit()


def write_spec(
    path: Path,
    status: str,
    baseline: str | _Omit,
    *,
    prose_status: str | None = None,
    closes_deferred: object = None,
    operator_actions: object = None,
    deferred=None,
    legacy_baseline: str | None | _Omit = OMIT,
) -> None:
    """Write a spec the way the real bmad-dev-auto skill does. The skill's step-03
    stamps `baseline_revision` and NEVER `baseline_commit` (that name exists only
    in the orchestrator's synthesized result.json), so this fixture stamps the
    same key — a reader that only knows `baseline_commit` must fail a test here,
    not sail through production (issue #89).

    ``legacy_baseline`` adds the OTHER key, and exists because until #716 this
    fixture *could not express the bug*: a spec that carries both is exactly what
    `runs.rearm_escalation` manufactures (it inserts `baseline_revision` and never
    removes a pre-existing `baseline_commit`), and no fixture could produce one, so
    the precedence between them was untestable. ``OMIT`` writes no key at all
    (the default, and what every pre-existing caller gets — `tests/test_verify.py`
    asserts on that absence). ``None`` writes a bare ``baseline_commit:`` line, the
    YAML-null shape. Any other value is written as a quoted scalar, including ``""``
    for the empty-value shape that a ``dict.get(k, default)`` chain selects but a
    non-empty test cannot see.

    ``baseline`` accepts ``OMIT`` too, for the legacy-only spec: `baseline_revision`
    is then absent and `baseline_commit` is the only claim on the file.

    ``closes_deferred`` writes the story-declared ledger-closure field (#234): a
    list renders as a YAML flow sequence, and a bare string renders as a scalar —
    the wrong-container mistake whose handling must not depend on which file it
    was made in.

    ``operator_actions`` writes the park declaration (#335) as a real YAML BLOCK
    sequence — the shape the dev prompt asks a session for, and the shape a human
    reads back — so the reading under test is the one production sees. A non-list
    renders as a scalar, which is the wrong-container mistake for this field
    too (a bare string is iterable, so a lenient reader would turn one
    instruction into a list of characters).

    ``deferred`` adds the post-#2640 frontmatter list using
    :func:`render_deferred`. ``None`` omits the field entirely (the pre-#2640
    shape); ``[]`` emits an explicit empty list. It is rendered last so adding
    this fixture capability does not reorder either pre-existing declaration.
    """
    declare = ""
    if isinstance(closes_deferred, list):
        declare = f"closes_deferred: [{', '.join(closes_deferred)}]\n"
    elif closes_deferred is not None:
        declare = f"closes_deferred: {closes_deferred}\n"
    if isinstance(operator_actions, list):
        rendered = "".join(f"  - {a}\n" for a in operator_actions)
        declare += f"operator_actions:\n{rendered}" if rendered else "operator_actions: []\n"
    elif operator_actions is not None:
        declare += f"operator_actions: {operator_actions}\n"
    if deferred is not None:
        declare += render_deferred(deferred)
    claims = "" if baseline is OMIT else f"baseline_revision: '{baseline}'\n"
    if legacy_baseline is not OMIT:
        claims += (
            "baseline_commit:\n"
            if legacy_baseline is None
            else f"baseline_commit: '{legacy_baseline}'\n"
        )
    body = (
        f"---\ntitle: 'test'\ntype: 'feature'\nstatus: '{status}'\n"
        f"{claims}{declare}---\n\n## Intent\n\ntest spec\n"
    )
    if prose_status is not None:
        # mirror bmad-dev-auto's terminal finalize: it appends a `## Auto Run
        # Result` prose block (carrying a `Status:` line) but can leave the
        # frontmatter `status` short of the success value — the exact draft-vs-done
        # split that the orchestrator's reconcile repairs.
        body += f"\n## Auto Run Result\n\n- Status: {prose_status}\n\nSummary: test.\n"
    path.write_text(body)


def spec_path(paths: ProjectPaths, story_key: str) -> Path:
    return paths.implementation_artifacts / f"spec-{story_key}.md"


def committing_crash_state(
    paths: ProjectPaths, engine, *, post_squash: bool = False, operator_actions: list | None = None
) -> str:
    """Persist the exact state.json shape from issue #115: a task at COMMITTING
    (the save right after advance(COMMITTING), before finalize_commit / the DONE
    save that stamps commit_sha). Fully verified on disk: attempt work committed
    above baseline (only the work file — sweeping the still-untracked sprint
    board into the commit would make a later baseline reset delete it), spec at
    done, sprint synced at DEV time. review_cycle stays 0 — the
    _skip_review_and_commit path reaches COMMITTING with zero review sessions.
    With post_squash, finalize_commit already ran before the death (squashed
    commit at HEAD, clean tree) but commit_sha was never persisted.

    With ``operator_actions``, the crashed story is a PARK (#335): spec + board at
    `awaiting-operator` and the actions already latched on the task, exactly as
    `_park_awaiting_operator` leaves it before `advance(COMMITTING)`. That latch
    is the whole point — it is what the resume arm re-derives the final phase
    from, with no code of its own. Returns the baseline sha."""
    parked = bool(operator_actions)
    status = "awaiting-operator" if parked else "done"
    baseline = rev_parse_head(paths.project)
    src = paths.project / "src.txt"
    src.write_text(src.read_text() + "change for 1-1-a\n")
    git(paths.project, "add", "src.txt")
    git(paths.project, "commit", "-q", "-m", "attempt work for 1-1-a")
    sp = spec_path(paths, "1-1-a")
    write_spec(sp, status, baseline, operator_actions=operator_actions)
    write_sprint(paths, {"1-1-a": status})
    if post_squash:
        finalize_commit(paths.project, baseline, "pre-crash squash")

    task = StoryTask(story_key="1-1-a", epic=1, phase=Phase.COMMITTING, attempt=1)
    task.review_cycle = 0
    task.baseline_commit = baseline
    task.baseline_untracked = []
    task.spec_file = str(sp)
    task.operator_actions = list(operator_actions or [])
    task.record_session(
        SessionRecord(
            task_id="1-1-a-dev-1",
            role="dev",
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": "1-1-a",
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "escalations": [],
                "followup_review_recommended": False,
            },
        )
    )
    engine.state.tasks[task.story_key] = task
    engine._save()
    return baseline


def dev_effect(
    paths: ProjectPaths,
    story_key: str,
    *,
    final_status: str = "done",
    followup_review: bool = True,
    prose_status: str | None = None,
    seen: list[str] | None = None,
    write_src: bool = True,
    closes_deferred: object = None,
    operator_actions: object = None,
    park_asserted: object = OMIT,
    deferred=None,
):
    """Simulate a successful bmad-dev-auto session: it self-finalizes the spec
    (no in-review handoff — always straight to ``done``) but never touches the
    bmad_loop's sprint board (the orchestrator is the single sprint-status
    writer). ``final_status`` lets a test leave the spec short of the success
    status to exercise the dev-verify gating. ``followup_review`` mirrors the
    skill's `followup_review_recommended` signal (PR #2505) — defaults True so
    the review-flow tests still run the review under the default
    ``review.trigger = "recommended"``; set False to exercise the skip path.
    ``prose_status`` appends a terminal ``## Auto Run Result`` block with that
    Status line — pair it with a non-terminal ``final_status`` to reproduce the
    skill leaving frontmatter behind its prose (the reconcile path).

    ``operator_actions`` pairs with ``final_status="awaiting-operator"`` to
    simulate a session that finished its agent-doable work and parked the rest on
    a human (#335); it is written to the spec frontmatter only, never to
    result.json, because the engine re-reads the spec for it.

    ``seen``, when given, collects `src.txt` as the session found it on entry — the
    patch-restore tests assert the re-driven session ran against the RESTORED diff.
    ``write_src=False`` then keeps the session from appending its own line, so what
    lands in the tree is exactly what the restore laid down (the applied patch is
    the session's proof of work; a second edit would muddy the assertion).

    ``deferred`` records post-#2640 review findings in the spec frontmatter; the
    simulated session still never writes the deferred-work ledger itself."""

    def effect(spec: SessionSpec) -> SessionResult:
        baseline = rev_parse_head(paths.project)
        source = paths.project / "src.txt"
        if seen is not None:
            seen.append(source.read_text())
        if write_src:
            source.write_text(source.read_text() + f"change for {story_key}\n")
        sp = spec_path(paths, story_key)
        write_spec(
            sp,
            final_status,
            baseline,
            prose_status=prose_status,
            closes_deferred=closes_deferred,
            operator_actions=operator_actions,
            deferred=deferred,
        )
        # deliberately NO set_sprint: the dev skill does not write sprint-status
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "tasks_total": 3,
                "tasks_done": 3,
                "verification": [],
                "escalations": [],
                "followup_review_recommended": followup_review,
                "park_asserted": (
                    final_status == "awaiting-operator" if park_asserted is OMIT else park_asserted
                ),
            },
        )

    return effect


# bmad-dev-auto is the sole dev skill, so the generic effect IS the dev effect.
# Alias kept so existing call sites that spell out the decoupled path still read.
generic_dev_effect = dev_effect


def review_effect(
    paths: ProjectPaths, story_key: str, clean: bool, patched: int = 0, finalized: bool = True
):
    """Simulate a follow-up review pass — a bmad-dev-auto re-invocation on the
    done spec (BMAD-METHOD #2508). A review pass always finalizes the spec to
    ``done`` and re-sets `followup_review_recommended`; the orchestrator
    synthesizes the result the same way it does for a dev pass. ``clean=True``
    means the pass no longer recommends a follow-up (the loop converges);
    ``clean=False`` means it still does (the orchestrator loops). ``patched`` is
    accepted for call-site compatibility and otherwise unused.

    ``finalized=False`` leaves the spec at a non-terminal ``in-progress`` status
    (and does not advance the sprint), so when the review budget is exhausted the
    post-loop ``_verify_review`` gate fails — the genuine-non-convergence path
    that defers + rolls back, as opposed to a finalized story that merely keeps
    recommending a follow-up (which the orchestrator now commits)."""

    def effect(spec: SessionSpec) -> SessionResult:
        sp = spec_path(paths, story_key)
        baseline = _spec_baseline(sp)
        status = "done" if finalized else "in-progress"
        # A review pass rewrites the status, not the whole frontmatter — carry any
        # `closes_deferred:` declaration through verbatim, as the real skill does.
        write_spec(sp, status, baseline, closes_deferred=_spec_closes_deferred(sp))
        if finalized:
            set_sprint(paths, story_key, "done")
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": story_key,
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "status": status,
                "followup_review_recommended": not clean,
                "escalations": [],
            },
        )

    return effect


def _spec_closes_deferred(path: Path) -> object:
    """The spec's `closes_deferred:` declaration as `write_spec` would re-render
    it — a list for a flow sequence, the raw text otherwise. None when absent."""
    for line in path.read_text().splitlines():
        if line.startswith("closes_deferred:"):
            value = line.split(":", 1)[1].strip()
            if value.startswith("[") and value.endswith("]"):
                return [p.strip() for p in value[1:-1].split(",") if p.strip()]
            return value
    return None


def _spec_baseline(path: Path) -> str:
    """Read back whichever baseline key a spec carries: `write_spec` stamps
    `baseline_revision` like the real skill, but hand-rolled fixture specs (and
    re-arm's re-stamp) may carry either."""
    for line in path.read_text().splitlines():
        if line.startswith(("baseline_commit:", "baseline_revision:")):
            return line.split(":", 1)[1].strip().strip("'\"")
    return ""


def ignore_before_commit(project: ProjectPaths, *patterns: str) -> None:
    """Append gitignore patterns, leaving the file staged for a later commit.

    Appends rather than rewrites: the sandbox template ships `.bmad-loop/runs/`,
    and clobbering it leaves the run dir tracked, so `worktree_clean()` then fails
    for a reason that has nothing to do with the test. Leaving the change
    UNCOMMITTED is what lets a following `write_ledger(..., commit=True)` succeed —
    once the rule is committed, `git add -A` stages nothing for the now-ignored
    ledger and the commit fails on an empty index.
    """
    gitignore = project.project / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8")
    prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
    gitignore.write_text(prefix + "".join(f"{pattern}\n" for pattern in patterns), encoding="utf-8")


def crash_at_merge_back(engine, *, after: str = "merge") -> None:
    """Kill the host inside the isolated landing arm, in one of its three windows.

    `WorktreeFlow.integrate_unit`'s landing arm runs merge -> carry -> latch, and
    each gap has its own recovery contract:

    - ``"commit"``: after the BUILT save, before `merge_local` (DW-385). The unit
      commit exists on its mounted branch; no `unit-merge-started` row was written.
    - ``"merge"``: after `merge_local`, before `_carry_isolated_ledger_writes`. The
      branch landed and the worktree is gone; no ledger write happened.
    - ``"carry"``: after the whole carry, before `isolated_ledger_carried` is set
      and saved. This is the window that pins call-site latching — a latch moved
      inside the base hook is already durable here, so the resume finds the task
      latched and never replays.

    `_emit("post_merge")` cannot stand in for either: it fires above the teardown,
    so the crash would land outside the window under test.

    Replaces a method on the engine INSTANCE rather than monkeypatching the class.
    `WorktreeFlow` is handed `carry_isolated_ledger_writes=lambda task:
    self._carry_isolated_ledger_writes(task)`, a late-binding lambda, so instance
    assignment is what the callback sees. ``"commit"`` replaces `merge_local` on
    the engine's `WorktreeFlow` instance, which `integrate_unit` calls via `self`.
    """
    if after not in ("commit", "merge", "carry"):
        raise ValueError(f"unknown crash window: {after!r}")
    if after == "commit":

        def crash_before_merge(*_args, **_kwargs) -> None:
            raise RuntimeError("host died after the DONE save, before the merge")

        engine._worktree_flow.merge_local = crash_before_merge
        return
    if after == "merge":

        def crash_before_carry(_task) -> None:
            raise RuntimeError("host died after merge, before the ledger carry")

        engine._carry_isolated_ledger_writes = crash_before_carry
        return

    original = engine._carry_isolated_ledger_writes

    def crash_after_carry(task) -> None:
        original(task)
        raise RuntimeError("host died after the ledger carry, before its latch")

    engine._carry_isolated_ledger_writes = crash_after_carry


# ----------------------------------------------------------- sweep helpers


# The two ledger byte strings the DW-204/DW-229/DW-230 readable-ledger rows screen on,
# shared by test_cli and test_tui_app so the CLI and TUI surfaces are provably graded on
# the SAME bytes: 0xff is not a legal UTF-8 start byte in any position (the decode fault
# the refusal itself reports), and the readable counterpart must actually decode, since
# an ABSENT ledger takes a different arm of the probe and cannot stand in for it.
UNDECODABLE_LEDGER = b"### DW-1: broken\n\xff\xfe not utf-8\n"
READABLE_LEDGER = b"### DW-1: fine\nstatus: open\n"


def write_ledger(paths: ProjectPaths, statuses: dict[str, str], commit: bool = True) -> None:
    """Write a DW-format deferred-work ledger; statuses maps id -> status
    value. Committed by default — sweeps start from a clean tree."""
    parts = ["# Deferred Work\n"]
    for dw_id, status in statuses.items():
        parts.append(
            f"### {dw_id}: item {dw_id}\n\norigin: test, 2026-06-01\n"
            f"location: src.txt:1\nreason: test entry.\nstatus: {status}\n"
        )
    paths.deferred_work.write_text("\n".join(parts), encoding="utf-8")
    if commit:
        git(paths.project, "add", "-A")
        git(paths.project, "commit", "-q", "-m", "ledger")


def write_gated_ledger(paths: ProjectPaths, entries, commit: bool = True) -> None:
    """`write_ledger` plus the lines a hard gate is written on: `entries` maps a
    DW id to `(status, extra_field_lines)`, appended verbatim after `status:` so a
    test can spell a `gate:` line, a prose `HARD GATE:`, or a deliberately broken
    one exactly as a human would.

    Committed by default, like `write_ledger` and for the same reason: the engine
    paths that dispatch a story need a clean tree. `validate` reads the file
    directly and never looks at git, so its callers pass `commit=False` and skip
    the git round-trip.
    """
    parts = ["# Deferred Work\n"]
    for dw_id, (status, extra) in entries.items():
        tail = "".join(f"{line}\n" for line in extra)
        parts.append(
            f"### {dw_id}: item {dw_id}\n\norigin: test, 2026-06-01\n"
            f"location: src.txt:1\nreason: test entry.\nstatus: {status}\n{tail}"
        )
    paths.deferred_work.write_text("\n".join(parts), encoding="utf-8")
    if commit:
        git(paths.project, "add", "-A")
        git(paths.project, "commit", "-q", "-m", "ledger")


def mark_ledger_done(paths: ProjectPaths, dw_ids, date: str = "2026-06-11") -> None:
    from bmad_loop import deferredwork

    for dw_id in dw_ids:
        deferredwork.mark_done(paths.deferred_work, dw_id, date, "built in test")


def write_legacy_ledger(paths: ProjectPaths, text: str, commit: bool = True) -> None:
    """Write a freeform (pre-DW-format) deferred-work ledger verbatim."""
    paths.deferred_work.write_text(text, encoding="utf-8")
    if commit:
        git(paths.project, "add", "-A")
        git(paths.project, "commit", "-q", "-m", "legacy ledger")


def migrate_effect(paths: ProjectPaths, new_ledger_text: str, mapping):
    """Simulate a /bmad-loop-sweep --migrate session: rewrites the ledger to
    canonical DW format and reports the manifest-key -> dw_id mapping."""

    def effect(spec: SessionSpec) -> SessionResult:
        paths.deferred_work.write_text(new_ledger_text, encoding="utf-8")
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "deferred-sweep-migrate",
                "mapping": list(mapping),
                "escalations": [],
            },
        )

    return effect


def bundle_spec_path(paths: ProjectPaths, name: str) -> Path:
    return paths.implementation_artifacts / f"spec-dw-{name}.md"


def triage_effect(result_json: dict):
    """Simulate a deferred-sweep triage session returning the given result."""

    def effect(spec: SessionSpec) -> SessionResult:
        return SessionResult(status="completed", result_json=result_json)

    return effect


def bundle_dev_effect(
    paths: ProjectPaths,
    name: str,
    dw_ids,
    mark_ledger: bool = False,
    followup_review: bool = True,
    final_status: str = "done",
    prose_status: str | None = None,
    deferred=None,
    write_src: bool = True,
):
    """Simulate a bmad-dev-auto bundle dev session: edits code and self-finalizes
    the bundle spec to ``done`` (no in-review handoff). On the decoupled path the
    orchestrator owns the ledger, so by default the session does NOT touch it;
    ``mark_ledger=True`` is kept only for the legacy-marking path in older tests.
    ``followup_review`` mirrors `followup_review_recommended` — defaults True so
    the bundle review runs under the default trigger = "recommended". ``final_status``
    / ``prose_status`` / ``deferred`` / ``write_src`` mirror ``dev_effect``: pair
    a non-terminal ``final_status`` with ``prose_status="done"`` to reproduce the
    skill finalizing in prose only; ``write_src=False`` expresses a session whose
    only post-baseline diff comes from orchestrator ledger bookkeeping."""

    def effect(spec: SessionSpec) -> SessionResult:
        baseline = rev_parse_head(paths.project)
        source = paths.project / "src.txt"
        if write_src:
            source.write_text(source.read_text() + f"change for dw-{name}\n")
        sp = bundle_spec_path(paths, name)
        # mirror the skill: always self-finalize the bundle spec straight to done
        write_spec(sp, final_status, baseline, prose_status=prose_status, deferred=deferred)
        if mark_ledger:
            mark_ledger_done(paths, dw_ids)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": f"dw-{name}",
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "tasks_total": 1,
                "tasks_done": 1,
                "verification": [],
                "escalations": [],
                "dw_ids": list(dw_ids),
                "followup_review_recommended": followup_review,
            },
        )

    return effect


def bundle_review_effect(paths: ProjectPaths, name: str, clean: bool = True):
    """Simulate a follow-up review pass over a bundle spec — a bmad-dev-auto
    re-invocation on the done bundle spec (no sprint-status entry for bundles).
    ``clean=True`` converges; ``clean=False`` keeps recommending a follow-up."""

    def effect(spec: SessionSpec) -> SessionResult:
        sp = bundle_spec_path(paths, name)
        baseline = _spec_baseline(sp)
        write_spec(sp, "done", baseline)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": f"dw-{name}",
                "spec_file": str(sp),
                "baseline_commit": baseline,
                "status": "done",
                "followup_review_recommended": not clean,
                "escalations": [],
            },
        )

    return effect


def bundle_dev_escalates(paths: ProjectPaths, name: str, dw_ids, detail: str = "intent gap"):
    """Simulate a bmad-dev-auto bundle session that hits an intent gap during its
    inline review: it reverts its attempt, saves a patch, writes the bundle spec
    ``blocked``, and surfaces a CRITICAL escalation naming the spec — so the run
    pauses for `bmad-loop resolve --restore-patch`. ``spec_file`` in the result lets
    ``_record_dev_spec`` latch ``task.spec_file`` (the restore re-arm's in-review
    target), and the ``blocked`` status keeps the dw ids open (not synced done)."""

    def effect(spec: SessionSpec) -> SessionResult:
        sp = bundle_spec_path(paths, name)
        baseline = rev_parse_head(paths.project)
        write_spec(sp, "blocked", baseline)
        return SessionResult(
            status="completed",
            result_json={
                "workflow": "auto-dev",
                "story_key": f"dw-{name}",
                "spec_file": str(sp),
                "dw_ids": list(dw_ids),
                "escalations": [
                    {"type": "bundle-item-blocked", "severity": "CRITICAL", "detail": detail}
                ],
            },
        )

    return effect


# --------------------------------------------------------- escalated-run scaffolds


@dataclass
class EscalatedRun:
    """What `escalated_run` built, so each caller can unpack only what it asserts on."""

    run_dir: Path
    state: RunState
    task: StoryTask


def escalated_run(
    project: Path,
    run_id: str = "r1",
    *,
    story_key: str = "s1",
    epic: int = 1,
    attempt: int = 1,
    review_cycle: int = 0,
    baseline_commit: str | None = None,
    started_at: str = "now",
    paused_reason: str = "CRITICAL escalation",
    source: str = "sprint-status",
    spec_file: str | None = None,
    restore_patch: str | None = None,
    sentinel_kind: str = "",
    worktree_path: str = "",
    with_session: bool = False,
    git_project: bool = False,
    run_type: str = "story",
) -> EscalatedRun:
    """A saved RunState paused at a CRITICAL escalation, with one ESCALATED task —
    the shared shape behind test_runs / test_resolve / test_cli, whose three local
    copies had drifted into different defaults, different return tuples, and one
    unique kwarg each. Parameterized as a superset rather than lowest-common-
    denominator: every field a caller relied on is still reachable, so no test's
    fixture-specific assertion is weakened by the dedup.

    ``with_session`` appends the completed review SessionRecord the resolve-context
    builder reads. ``run_type`` defaults to the story pipeline; ``"sweep"`` builds the
    escalated SWEEP run that `runs.unreadable_sweep_ledger` is scoped to (an escalated
    sweep is a real state — the ledger gate at resolve's entry is graded on it).
    ``git_project`` makes ``state.project`` a REAL repo (spec files
    already written are committed, run state is gitignored) so `rearm_escalation`'s
    baseline snapshot refresh actually runs and `baseline_commit` defaults to HEAD.
    That refresh reads `state.code_root`, not `state.project`; the two name the same
    directory for this fixture only because the RunState below records no
    `repo_root`, and `code_root` is defined as `repo_root or project` — a caller that
    ever adds an override must git-init THAT tree, not this one. In a bare tmp_path
    the refresh's git calls raise `verify.GitError`, which re-arm swallows (a
    non-repo project must not fail re-arm) but journals as
    `rearm-baseline-advance-failed` while the old baseline stands — degraded and
    visible, not silent, so a test asserting the advance must pass ``git_project``
    rather than read a no-op as success.
    """
    project = Path(project)
    if git_project:
        (project / ".gitignore").write_text(".bmad-loop/\n")  # keep run state out of the snapshot
        git(project, "init", "-q", "-b", "main")
        git(project, "config", "user.email", "test@test")
        git(project, "config", "user.name", "test")
        git(project, "add", "-A")
        git(project, "commit", "-q", "-m", "initial")
        if baseline_commit is None:
            baseline_commit = git(project, "rev-parse", "HEAD")

    task = StoryTask(
        story_key=story_key,
        epic=epic,
        phase=Phase.ESCALATED,
        attempt=attempt,
        review_cycle=review_cycle,
        baseline_commit=baseline_commit,
        spec_file=spec_file,
        restore_patch=restore_patch,
        sentinel_kind=sentinel_kind,
        worktree_path=worktree_path,
        # the mount's mint-time identity (DW-446) when the caller built the mount
        # first; None otherwise, which re-arm/resume backfill
        worktree_identity=(
            platform_util.root_identity_record(Path(worktree_path)) if worktree_path else None
        ),
    )
    if with_session:
        task.sessions.append(
            SessionRecord(task_id=f"{story_key}-review-1", role="review", status="completed")
        )
    state = RunState(
        run_id=run_id,
        project=str(project),
        started_at=started_at,
        run_type=run_type,
        paused_reason=paused_reason,
        paused_stage=PAUSE_ESCALATION,
        paused_story_key=story_key,
        tasks={story_key: task},
        source=source,
    )
    run_dir = project / ".bmad-loop" / "runs" / run_id
    save_state(run_dir, state)
    # the run dir's mint-time identity (DW-446), as the composers record it
    state.run_dir_identity = platform_util.root_identity_record(run_dir)
    save_state(run_dir, state)
    return EscalatedRun(run_dir=run_dir, state=state, task=task)


def clear_escalation_pause(run: EscalatedRun) -> EscalatedRun:
    """Persist ``run`` with its pause cleared and its task still ESCALATED: the
    state a resume leaves when it clears the pause and its engine exits before the
    run ends (#958). Mutates and returns ``run`` so a caller can chain it on
    `escalated_run`."""
    run.state.clear_pause()
    save_state(run.run_dir, run.state)
    return run


# DW-522: an in-place run paused on a story whose attempt committed above its
# baseline — shared by the `rearm_for_reverify` (tests/test_runs.py) and
# `resolve --reverify` (tests/test_cli.py) tests.
_REVERIFY_KEY = "1-1-a"
_REVERIFY_SPEC_REL = "_bmad-output/implementation-artifacts/1-1-a.md"
_REVERIFY_SPEC_BYTES = (
    b"---\r\ntitle: t\r\nstatus: in-review\r\n---\r\n\r\n## Intent\r\n\r\nbody\r\n"
)


def _reverify_run(tmp_path, *, phase="deferred", spec="live", env_fault_site=None):
    """An in-place run paused on a story whose attempt committed above its baseline:
    the reported shape (isolation none, rollback off). `phase` is the story's terminal
    phase; `spec` is "live" (in the artifacts dir) or "stashed" (moved under the run
    dir the way `Engine._defer` stashes it)."""
    from bmad_loop.model import PAUSE_ESCALATION, Phase, SessionRecord

    project = tmp_path / "proj"
    config = project / "_bmad" / "bmm" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "implementation_artifacts: '{project-root}/_bmad-output/implementation-artifacts'\n"
        "planning_artifacts: '{project-root}/_bmad-output/planning-artifacts'\n",
        encoding="utf-8",
    )
    (project / ".gitignore").write_text(".bmad-loop/\n", encoding="utf-8")
    git(project, "init", "-q", "-b", "main")
    git(project, "config", "user.email", "test@test")
    git(project, "config", "user.name", "test")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "initial")
    baseline = git(project, "rev-parse", "HEAD")
    (project / "app.py").write_text("print('attempt')\n", encoding="utf-8")
    git(project, "add", "app.py")
    git(project, "commit", "-q", "-m", "attempt")

    run_dir = project / ".bmad-loop" / "runs" / "r1"
    spec_path = project / _REVERIFY_SPEC_REL
    spec_path.parent.mkdir(parents=True)
    if spec == "live":
        spec_path.write_bytes(_REVERIFY_SPEC_BYTES)
    else:
        stash = runs.deferred_stash_path(run_dir, _REVERIFY_KEY, spec_path.name)
        stash.parent.mkdir(parents=True)
        stash.write_bytes(_REVERIFY_SPEC_BYTES)

    task = StoryTask(
        story_key=_REVERIFY_KEY,
        epic=1,
        phase=Phase.DEFERRED if phase == "deferred" else Phase.ESCALATED,
        attempt=2,
        review_cycle=1,
        followup_reviews_spent=1,
        baseline_commit=baseline,
        baseline_untracked=[],
        spec_file=_REVERIFY_SPEC_REL,
        defer_reason="verify failed: e2e" if phase == "deferred" else None,
        env_fault_site=env_fault_site,
        salvage_refile_pending=True,
        resolved_redrive=False,
        board_advance_intended="review",
    )
    task.sessions.append(
        SessionRecord(
            task_id="1-1-a-dev-2", role="dev", status="completed", result_json={"status": "done"}
        )
    )
    state = RunState(
        run_id="r1",
        project=str(project),
        started_at="2026-10-01T10:00:00",
        repo_root=str(project.resolve()),
        paused_reason="manual recovery",
        paused_stage=PAUSE_ESCALATION,
        paused_story_key=_REVERIFY_KEY,
        tasks={_REVERIFY_KEY: task},
    )
    save_state(run_dir, state)
    state.run_dir_identity = platform_util.root_identity_record(run_dir)
    save_state(run_dir, state)
    return run_dir, spec_path


# --- worked-time clock: shared seam and cross-mode invariant guard ---------------
#
# Time is driven through `engine._wall_now` (never slept: Windows timer resolution),
# from a fake epoch far past any real journal `ts`, so a real row can never pass for
# a sign of life. `step` advances the clock by that much on every read, for flows
# with no session to tick inside (a verify-only replay).

_CLOCK_T0 = 5_000_000_000.0


class _WallClock:
    def __init__(self, step: float = 0.0) -> None:
        self.now = _CLOCK_T0
        self.step = step

    def __call__(self) -> float:
        now = self.now
        self.now += self.step
        return now

    def tick(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def wall(monkeypatch) -> _WallClock:
    clock = _WallClock()
    monkeypatch.setattr("bmad_loop.engine._wall_now", clock)
    return clock


def assert_work_clock_invariants(state: RunState) -> None:
    """The worked-time clock's cross-mode invariants over a persisted run state:
    one unit at a time (at most one open clock), a terminal task's clock is closed,
    the since-restart figure never exceeds the cumulative one, and the two are
    tracked together (both None, or both set)."""
    open_keys = [key for key, task in state.tasks.items() if task.worked_since is not None]
    assert len(open_keys) <= 1, f"more than one open worked-time clock: {open_keys}"
    for key, task in state.tasks.items():
        if task.terminal:
            assert task.worked_since is None, f"{key}: terminal ({task.phase}) with an open clock"
        assert (task.worked_s is None) == (
            task.restart_worked_s is None
        ), f"{key}: worked_s={task.worked_s!r} but restart_worked_s={task.restart_worked_s!r}"
        if task.worked_s is not None and task.restart_worked_s is not None:
            assert (
                task.restart_worked_s <= task.worked_s
            ), f"{key}: restart_worked_s {task.restart_worked_s} > worked_s {task.worked_s}"
