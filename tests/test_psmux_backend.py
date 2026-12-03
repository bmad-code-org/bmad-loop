"""psmux backend unit tests.

Deterministic: the single subprocess seam (``tmux_base.subprocess.run``) is
mocked, so these run on any OS. Shell source shipped as ``-EncodedCommand`` is
decoded back (base64 → UTF-16LE) to assert its composition.
"""

import base64
import os
import re
import subprocess

import pytest
from conftest import PINNED_PSMUX, PINNED_PWSH

from bmad_loop.adapters import multiplexer, psmux_backend, tmux_base
from bmad_loop.adapters.multiplexer import MultiplexerError, get_multiplexer
from bmad_loop.adapters.psmux_backend import PsmuxMultiplexer
from bmad_loop.adapters.tmux_backend import TmuxMultiplexer
from bmad_loop.adapters.tmux_base import TmuxError

# The real resolver, captured before conftest pins it for every test.
_REAL_PWSH_PATH = PsmuxMultiplexer._pwsh_path
_REAL_PSMUX_PATH = PsmuxMultiplexer._psmux_path


class _RecordRun:
    """Stand-in for subprocess.run that records every spawn's argv and kwargs."""

    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = ""):
        self.calls: list[tuple[list, dict]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout

    @property
    def argv(self):
        return self.calls[-1][0]

    @property
    def kwargs(self):
        return self.calls[-1][1]

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        # A new-window answers a window id unless a test scripts stdout, as the
        # real one does: one that prints none raises.
        out = self.stdout or ("@1 %1\n" if "new-window" in argv[:3] else "")
        return subprocess.CompletedProcess(argv, self.returncode, stdout=out, stderr=self.stderr)


@pytest.fixture
def rec(monkeypatch):
    recorder = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", recorder)
    return recorder


def _decode(encoded: str) -> str:
    return base64.b64decode(encoded).decode("utf-16-le")


def _pwsh_payload(argv: list, pwsh: str = PINNED_PWSH) -> str:
    """Assert the last arg is one call-operator line launching ``pwsh`` with
    -EncodedCommand; return the decoded shell source."""
    call = f"& {psmux_backend._pwsh_quote(pwsh)} '-NoProfile' '-EncodedCommand' "
    launched = re.fullmatch(re.escape(call) + r"'([A-Za-z0-9+/=]+)'", argv[-1])
    assert launched is not None, argv[-1]
    return _decode(launched[1])


# ------------------------------------------------------------------ decoding


def test_run_decodes_utf8_with_backslashreplace(rec):
    PsmuxMultiplexer()._run(["list-windows"])
    assert rec.kwargs["encoding"] == "utf-8"
    assert rec.kwargs["errors"] == "backslashreplace"


# ---------------------------------------------------------------- new_window


def test_new_window_ships_env_and_command_as_encoded_pwsh(rec, tmp_path):
    PsmuxMultiplexer().new_window(
        "s", "n", tmp_path, {"A": "x y", "B": "it's"}, "claude -p 'hi there'"
    )

    # the tmux-family scaffolding is the base's, spawned via the psmux binary,
    # with no -e flags — the env rides the encoded source's prelude instead
    assert rec.argv[:12] == [
        "psmux",
        "new-window",
        "-d",
        "-t",
        "=s:",
        "-n",
        "n",
        "-c",
        str(tmp_path),
        "-P",
        "-F",
        "#{window_id} #{pane_id}",
    ]
    assert len(rec.argv) == 13
    assert "-e" not in rec.argv

    source = _pwsh_payload(rec.argv)
    # teammate-clear prelude, then env prelude, then the call-operator command
    assert source.index("Remove-Item") < source.index("$env:A")
    assert "'CLAUDE_CODE_*'" in source
    assert "'CLAUDECODE*'" in source
    assert "'PSMUX_CLAUDE_TEAMMATE_MODE'" in source
    assert "$env:A = 'x y'; " in source
    assert "$env:B = 'it''s'; " in source
    assert source.endswith("& 'claude' '-p' 'hi there'")


def test_new_window_rejects_invalid_env_name(rec, tmp_path):
    mux = PsmuxMultiplexer()
    for bad in ("A-B", "1X", "A B", "", "SAFE\n"):
        with pytest.raises(MultiplexerError):
            mux.new_window("s", "n", tmp_path, {bad: "v"}, "cmd")
    assert rec.calls == []  # rejected before any spawn


def test_new_window_rejects_malformed_command(rec, tmp_path):
    mux = PsmuxMultiplexer()
    # unbalanced quote (shlex can't split it) and an empty command (`& ` alone
    # is a pwsh parse error) both fail as the seam type, before any spawn
    for bad in ("claude -p 'x", "", "   "):
        with pytest.raises(MultiplexerError):
            mux.new_window("s", "n", tmp_path, {}, bad)
    assert rec.calls == []


def test_parked_window_rejects_empty_argv(rec, tmp_path):
    with pytest.raises(MultiplexerError):
        PsmuxMultiplexer().new_parked_window("s", "n", tmp_path, [], "")
    assert rec.calls == []


def test_new_window_literalizes_shell_operators(rec, tmp_path):
    # the seam's `command` is a POSIX-quoted argv join, not a shell line: pwsh
    # re-quoting turns would-be operators into literal arguments
    PsmuxMultiplexer().new_window("s", "n", tmp_path, {}, "a && b | c")
    source = _pwsh_payload(rec.argv)
    assert source.endswith("& 'a' '&&' 'b' '|' 'c'")


def test_new_window_env_values_stay_inert_literals(rec, tmp_path):
    # Env values are attacker-shaped strings from the caller's perspective:
    # pwsh must receive each one as a single-quoted literal with no room for
    # interpolation, subexpression, or quote breakout.
    hostile = {
        "A": "it's",
        "B": "line1\nline2",
        "C": "$(Remove-Item x)",
        "D": "`; Write-Host pwned",
        "E": "",
        "F": "'; Remove-Item -Recurse 'C:\\ #",
    }
    PsmuxMultiplexer().new_window("s", "n", tmp_path, hostile, "prog")
    source = _pwsh_payload(rec.argv)
    for key, value in hostile.items():
        assert f"$env:{key} = '{value.replace(chr(39), chr(39) * 2)}'; " in source
    # with doubled quotes collapsed, every remaining quote must pair up — an
    # odd count means some value broke out of its literal
    assert source.replace("''", "").count("'") % 2 == 0


# ------------------------------------------- session-qualified window ids (#254)
# psmux mints window ids per server (one server per session), so a bare `@N`
# replayed as a `-t` target routes by the caller's $TMUX — the wrong server
# from a ctl pane. new_window and list_window_ids must therefore emit the
# `session:@N` form symmetrically (psmux/psmux#483), or window_alive's
# membership check reads every window as dead.


def _window_fake(monkeypatch, new_window_id: str = "@2\n", listed: str = "@1\n@2\n"):
    """Script new-window to print an id and list-windows to list ids."""

    def fake(argv, **kwargs):
        out = new_window_id if argv[1] == "new-window" else listed
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)


def test_list_window_ids_returns_session_qualified_ids(monkeypatch):
    _window_fake(monkeypatch)
    assert PsmuxMultiplexer().list_window_ids("s") == ["s:@1", "s:@2"]


def test_list_windows_id_column_is_findable_in_list_window_ids(monkeypatch):
    """The ctl prune's kill verdict is a set membership ACROSS these two methods
    (#435): candidates carry list_windows' `window_id` column, the post-kill
    liveness check answers list_window_ids. Qualify one side only and every
    candidate reads as removed — the optimism the verdict exists to remove, with
    no error anywhere. The live gate (test_psmux_live) pins this too but needs
    Windows + psmux and is a manual CI gate; this one runs everywhere."""
    _window_fake(monkeypatch, listed="@1\t0\n@2\trun-x\n")
    rows = PsmuxMultiplexer().list_windows("s", ["window_id", "window_name"])
    assert [r[0] for r in rows] == ["s:@1", "s:@2"]  # guard: the column is populated

    _window_fake(monkeypatch, listed="@1\n@2\n")
    live = PsmuxMultiplexer().list_window_ids("s")
    assert all(row[0] in live for row in rows)


def test_list_windows_does_not_probe_options_for_an_empty_listing(monkeypatch, capsys):
    """An empty window listing ends the read here — no option probe, no warning.

    The base answers `[]` for a missing binary — after one failed spawn, silently —
    and for a session it PROVED gone (#525). Both are honest silences, and this
    wrapper is what would re-break them: it fetches the id-keyed options
    whenever an `@` column is asked for, so pressing on past an empty listing
    spends a second probe and then warns that the option listing failed — on a
    box with no multiplexer at all, or about a session that is legitimately
    gone. Since there are no rows to fill, the fetch could only ever be waste.

    Ablation: drop the `if not rows` short-circuit and both halves fail — the
    gone case gains a show-options spawn plus a warning, the unspawnable case
    gains a second doomed spawn and the same stray warning."""
    spawned: list[list[str]] = []

    def gone(argv, **_kwargs):
        spawned.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="psmux: no server running on session 's'"
        )

    monkeypatch.setattr(tmux_base.shutil, "which", lambda _name: "C:/bin/psmux.exe")
    monkeypatch.setattr(tmux_base.subprocess, "run", gone)
    mux = PsmuxMultiplexer()
    assert mux.list_windows("s", ["window_id", "@bmad_project"]) == []
    assert [a[1] for a in spawned] == ["list-windows"]  # never show-options
    assert capsys.readouterr().err == ""

    # ...and when the binary cannot be spawned at all, one doomed attempt, not
    # two: the base returns [] from the failed spawn and this wrapper stops
    # there rather than sending a second one after options that cannot exist.
    # The transport says so, never PATH — `which` decides only whether the
    # failure is worth a warning, so this half holds identically on a box that
    # has psmux and one that does not.
    spawned.clear()
    monkeypatch.setattr(tmux_base.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        tmux_base.subprocess,
        "run",
        lambda argv, **_k: spawned.append(argv) or _raise(FileNotFoundError(argv[0])),
    )
    assert mux.list_windows("s", ["window_id", "@bmad_project"]) == []
    assert [a[1] for a in spawned] == ["list-windows"]
    assert capsys.readouterr().err == ""


def _raise(exc: BaseException):
    raise exc


def test_scoped_options_contains_a_decode_fault(monkeypatch, capsys):
    """The SECOND probe of the two-probe read must degrade, not raise.

    A strict-codec leaf can decode the window listing cleanly and still fault on
    the option listing, so `_scoped_options` needs the same `UnicodeError` arm
    the base's listings carry (#525). Without it a raw `UnicodeDecodeError`
    escapes `list_windows` — a method the seam calls best-effort, whose callers
    catch nothing.

    Ablation: drop `UnicodeError` from the catch tuple and this fails on the
    raw decode error escaping."""

    def fake(argv, **_kwargs):
        if argv[1] == "show-options":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return subprocess.CompletedProcess(argv, 0, stdout="@1\n", stderr="")

    monkeypatch.setattr(tmux_base.shutil, "which", lambda _name: "C:/bin/psmux.exe")
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    rows = PsmuxMultiplexer().list_windows("s", ["window_id", "@bmad_project"])
    assert rows == [("s:@1", "")]  # the option column degrades to "unset"
    assert "show-options listing failed" in capsys.readouterr().err


def test_qualification_degrades_to_bare_on_colon_session(monkeypatch, tmp_path):
    # A `:` in the session name would split the target at the wrong colon on
    # replay — both methods degrade to the bare id identically (the #221 rule).
    _window_fake(monkeypatch)
    mux = PsmuxMultiplexer()
    assert mux.new_window("a:b", "n", tmp_path, {}, "prog") == "@2"
    assert mux.list_window_ids("a:b") == ["@1", "@2"]


def test_new_window_without_an_id_raises(monkeypatch, tmp_path):
    # psmux reads a `-n` value that starts with `-` as an option: new-window
    # exits 0, prints nothing and creates no window (#1061). That must raise,
    # never reach _qualified_window_id as "" and read later as a crashed session.
    # Ablation: drop the base's _require_window_id call and this returns "".
    _window_fake(monkeypatch, new_window_id="")
    with pytest.raises(
        TmuxError, match=r"new-window -n '-n' .*printed no window id.*could not be confirmed"
    ):
        PsmuxMultiplexer().new_window("s", "-n", tmp_path, {}, "prog")


def test_window_alive_accepts_new_window_id(monkeypatch, tmp_path):
    # Symmetry is the whole contract: the id new_window mints must be found by
    # list_window_ids, or the engine's liveness probe declares an instant crash.
    # The minted id is session-qualified (#254).
    _window_fake(monkeypatch)
    mux = PsmuxMultiplexer()
    window_id = mux.new_window("s", "n", tmp_path, {}, "prog")
    assert window_id == "s:@2"
    assert mux.window_alive("s", window_id) is True


@pytest.mark.parametrize(
    ("listed", "alive"),
    [("@1 0\n@2 1\n", False), ("@2 0\n", True), ("@2 0\n@2 1\n", True)],
)
def test_window_alive_reads_a_retained_dead_pane_as_dead(monkeypatch, tmp_path, listed, alive):
    # A user's `remain-on-exit on` keeps an exited CLI's window listed with a
    # dead pane (#950): the qualified id must match psmux's bare rows, and any
    # live pane of the window keeps it alive (a split's exited pane does not
    # kill the CLI beside it; measured on psmux 3.4.0 with list-panes -s).
    _window_fake(monkeypatch, listed=listed)
    mux = PsmuxMultiplexer()
    window_id = mux.new_window("s", "n", tmp_path, {}, "prog")
    assert window_id == "s:@2"
    assert mux.window_alive("s", window_id) is alive


def test_qualified_id_reaches_the_pipe_pane_target(rec, tmp_path):
    # #254 is about the `-t` argv, not the return value: the consumer must replay
    # the minted id verbatim, and this backend's pipe_pane override (the one verb
    # it reimplements) must not re-derive a bare target of its own.
    rec.stdout = "@2\n"
    mux = PsmuxMultiplexer()
    mux.pipe_pane(mux.new_window("s", "n", tmp_path, {}, "prog"), tmp_path / "run.log")
    assert rec.argv[1:4] == ["pipe-pane", "-t", "s:@2"]


def test_list_window_ids_transport_failure_still_raises(monkeypatch):
    # Qualification must not soften the liveness contract: a transport failure
    # raises rather than answering [] (which would read as "session crashed").
    def timeout(*_a, **_k):
        raise subprocess.TimeoutExpired(["psmux"], 30)

    monkeypatch.setattr(tmux_base.subprocess, "run", timeout)
    with pytest.raises(MultiplexerError):
        PsmuxMultiplexer().list_window_ids("s")


@pytest.mark.parametrize("listed", ["", "\n", "  \r\n"])
def test_an_exit_zero_empty_listing_raises_rather_than_reading_as_gone(monkeypatch, listed):
    # psmux's client prints whatever it read and exits 0 when the reply drops
    # (v3.4.0), and a live psmux session is never windowless. `[]` would tell
    # the liveness probe the CLI crashed and the prune that its kills landed.
    _window_fake(monkeypatch, listed=listed)
    mux = PsmuxMultiplexer()
    with pytest.raises(MultiplexerError, match="exited 0 with no rows"):
        mux.list_window_ids("s")
    with pytest.raises(MultiplexerError, match="exited 0 with no rows"):
        mux.window_alive("s", "s:@1")


def test_a_proved_gone_session_still_lists_empty(monkeypatch):
    # The raise covers exit-0 silence only: a session psmux says is gone keeps
    # its `[]`, so a prune can still report a real kill as removed.
    def gone(argv, **_kwargs):
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="psmux: no server running on session 's'"
        )

    monkeypatch.setattr(tmux_base.subprocess, "run", gone)
    assert PsmuxMultiplexer().list_window_ids("s") == []


# --------------------------------------------------------------- new_session


def test_new_session_bypasses_nesting_guard(rec, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_SSE_PORT", "1234")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("PSMUX_CLAUDE_TEAMMATE_MODE", "tmux")
    monkeypatch.setenv("Claude_Code_Mixed", "mixed")
    before = dict(os.environ)
    PsmuxMultiplexer().new_session("s", tmp_path, cols=80, lines=24)

    create_argv, create_kwargs = rec.calls[0]
    assert create_argv == [
        "psmux",
        "new-session",
        "-d",
        "-s",
        "s",
        "-n",
        "shell",
        "-c",
        str(tmp_path),
        "-x",
        "80",
        "-y",
        "24",
    ]
    # the no-op belt: create is verified by a has-session probe afterwards, then
    # a user's `destroy-unattached on` is turned off for this session, or
    # its last client detaching would reap it (#951)
    assert [argv for argv, _ in rec.calls[1:]] == [
        ["psmux", "has-session", "-t", "=s"],
        ["psmux", "set-option", "-t", "s", "destroy-unattached", "off"],
    ]
    assert create_kwargs["env"]["PSMUX_ALLOW_NESTING"] == "1"
    # the server this call boots keeps no warm pool and spawns no `__warm__`
    # standby: neither serves a `-c` session or a command-bearing window (#903)
    assert create_kwargs["env"]["PSMUX_NO_WARM"] == "1"
    # the claude session vars are scrubbed from the create env (the psmux server
    # this call may cold-start would otherwise hand them to every window)
    assert "CLAUDE_CODE_SSE_PORT" not in create_kwargs["env"]
    assert "CLAUDECODE" not in create_kwargs["env"]
    assert "PSMUX_CLAUDE_TEAMMATE_MODE" not in create_kwargs["env"]
    assert "Claude_Code_Mixed" not in create_kwargs["env"]
    # the bypass var and the scrub are confined to the child spawn
    assert dict(os.environ) == before


def test_new_session_omits_geometry_when_unset(rec, tmp_path):
    PsmuxMultiplexer().new_session("s", tmp_path)
    create_argv = rec.calls[0][0]
    assert "-x" not in create_argv
    assert "-y" not in create_argv


def test_new_session_exit_zero_noop_raises(monkeypatch, tmp_path):
    # The nesting guard's historical failure mode: new-session exits 0 having
    # created nothing. The belt verifies and blames session creation directly.
    def fake(argv, **kwargs):
        rc = 1 if argv[1] == "has-session" else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    with pytest.raises(MultiplexerError, match="was not created"):
        PsmuxMultiplexer().new_session("s", tmp_path)


def test_new_session_survives_a_failed_destroy_unattached_write(monkeypatch, tmp_path, capsys):
    # #951: the session exists once has-session answers; raising on the option
    # write would leave it untagged (the caller's tag write never runs), so the
    # failure is said instead. Ablation: let the TmuxError through and this raises.
    def fake(argv, **kwargs):
        rc = 1 if argv[1] == "set-option" else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="timed out")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    mux = PsmuxMultiplexer()
    mux.new_session("s", tmp_path)
    assert "could not set destroy-unattached off on s" in capsys.readouterr().err
    # Kept for a caller whose stderr reaches nobody, and handed out once.
    (note,) = mux.take_setup_notes()
    assert note.startswith("could not set destroy-unattached off on s")
    assert mux.take_setup_notes() == []


def test_new_session_failure_raises_multiplexer_error(monkeypatch, tmp_path):
    monkeypatch.setattr(tmux_base.subprocess, "run", _RecordRun(returncode=1, stderr="boom"))
    with pytest.raises(MultiplexerError):
        PsmuxMultiplexer().new_session("s", tmp_path)

    def timeout(*_a, **_k):
        raise subprocess.TimeoutExpired(["tmux"], 30)

    monkeypatch.setattr(tmux_base.subprocess, "run", timeout)
    with pytest.raises(MultiplexerError):
        PsmuxMultiplexer().new_session("s", tmp_path)


# ------------------------------------------------------ PSMUX_BARE_ENV (unsupported)


@pytest.fixture
def _bare_env_unwarned(monkeypatch):
    """Reset the once-per-process guard so each test grades its own firing."""
    monkeypatch.setattr(psmux_backend, "_BARE_ENV_WARNED", False)


@pytest.mark.parametrize("value", ["1", "true", "TRUE"])
def test_bare_env_mode_warns_once_per_process(
    rec, tmp_path, monkeypatch, capsys, _bare_env_unwarned, value
):
    """bmad-loop does not support `PSMUX_BARE_ENV` (psmux is on iff the value is
    "1" or case-insensitive "true" — `src/pane.rs:890-892`, source-read at
    v3.3.8): under it a session's window-0 shell loses `BMAD_LOOP_STATE_DIR` by
    inheritance and derives its own registry, so a command typed there can read
    a run as gone, and a coding CLI loses what its env dict does not name. The
    TUI's parked engine windows are no longer among the losses: they are handed
    both roots in their argv (#731). Said once per process, not per verb.

    Ablate the warning out of `_warn_if_bare_env` and this fails; ablate the
    `_BARE_ENV_WARNED` guard and the count reads two; restore the parked-window
    clause and the last assertion fails."""
    monkeypatch.setenv("PSMUX_BARE_ENV", value)
    mux = PsmuxMultiplexer()
    mux._run(["list-sessions"], check=False)
    mux._run(["list-sessions"], check=False)
    err = capsys.readouterr().err
    assert err.count("warning: PSMUX_BARE_ENV") == 1
    assert "does not support" in err
    assert "window-0 shell" in err and "credentials" in err
    assert "parked" not in err


@pytest.mark.parametrize("value", [None, "0", "", "yes"])
def test_bare_env_mode_off_stays_quiet(
    rec, tmp_path, monkeypatch, capsys, _bare_env_unwarned, value
):
    """The predicate is psmux's own: any value psmux reads as off must not warn,
    or the line becomes noise an operator learns to ignore. Ablate the
    `_bare_env_on` condition (warn unconditionally) and this fails."""
    if value is None:
        monkeypatch.delenv("PSMUX_BARE_ENV", raising=False)
    else:
        monkeypatch.setenv("PSMUX_BARE_ENV", value)
    PsmuxMultiplexer()._run(["list-sessions"], check=False)
    assert "PSMUX_BARE_ENV" not in capsys.readouterr().err


def test_bare_env_mode_detected_on_a_per_call_env(
    rec, tmp_path, monkeypatch, capsys, _bare_env_unwarned
):
    """`_run` judges the EFFECTIVE env — a per-call `env=` carrying the switch is
    what the spawned server would inherit, so it is what gets warned about."""
    monkeypatch.delenv("PSMUX_BARE_ENV", raising=False)
    env = {**os.environ, "PSMUX_BARE_ENV": "1"}
    PsmuxMultiplexer()._run(["list-sessions"], check=False, env=env)
    assert "PSMUX_BARE_ENV" in capsys.readouterr().err


# --------------------------------------------------------------- kill_session


def test_kill_session_uses_the_inherited_exact_match_target(rec, monkeypatch):
    # 3.3.8 honors the `=name` exact-match form (psmux/psmux#558), so the base's
    # argv is correct here and the override is gone. strict which-stub: the
    # base's guard must probe the psmux binary, not a copy-pasted "tmux".
    monkeypatch.setattr(
        psmux_backend.shutil,
        "which",
        lambda name: "C:\\bin\\psmux.exe" if name == "psmux" else None,
    )
    PsmuxMultiplexer().kill_session("s")
    assert rec.argv == ["psmux", "kill-session", "-t", "=s"]


def test_kill_session_no_binary_no_spawn(rec, monkeypatch):
    monkeypatch.setattr(psmux_backend.shutil, "which", lambda _name: None)
    PsmuxMultiplexer().kill_session("s")
    assert rec.calls == []


# ------------------------------------------------------- return target (#221)
# psmux runs one server per session, so the parked-window return target must be
# session-qualified: a bare %N replayed from the control session is at best
# unresolvable, at worst collides with a real control-session pane
# (psmux/psmux#483). The seam default (bare pane id) stays correct for tmux —
# whose switch-client rejects the qualified form — so the composition lives in
# this backend's override.


def _probe_fake(monkeypatch, answers: dict[str, tuple[int, str]]):
    """Script the display-message probes: fmt -> (returncode, stdout)."""

    def fake(argv, **kwargs):
        rc, out = answers[argv[-1]]
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")  # inside psmux
    monkeypatch.setenv("TMUX_PANE", "%9")  # the pane the probes pin to (gh-669)
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)


@pytest.mark.parametrize(
    ("pane", "session", "expected"),
    [
        ((0, "%9\n"), (0, "main\n"), "=main:%9"),
        ((0, "\n"), (0, "main\n"), None),
        # A resolvable own pane means we ARE inside the multiplexer; a failed
        # session-name probe degrades to the bare pane id, never to None (which
        # callers would record as "detach" and strand the client).
        ((0, "%9\n"), (1, ""), "%9"),
        # rc-0 empty stdout from the session probe must degrade the same way a
        # failed probe does — a "=:%9" target would misparse at replay.
        ((0, "%9\n"), (0, "\n"), "%9"),
        # A session name the `=session:%N` grammar cannot carry (a `:` would split
        # at the wrong colon on replay) degrades to the bare id too.
        ((0, "%9\n"), (0, "a:b\n"), "%9"),
    ],
    ids=[
        "session-qualified",
        "none-on-empty-pane",
        "bare-pane-when-session-probe-fails",
        "bare-pane-on-empty-session-name",
        "bare-pane-on-unqualifiable-session-name",
    ],
)
def test_return_target_from_the_pane_and_session_probes(monkeypatch, pane, session, expected):
    _probe_fake(monkeypatch, {"#{pane_id}": pane, "#{session_name}": session})
    assert PsmuxMultiplexer().current_return_target() == expected


def test_return_target_none_outside_mux(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(tmux_base.subprocess, "run", _RecordRun())
    assert PsmuxMultiplexer().current_return_target() is None


# ------------------------------------------------------------- parked window


def test_parked_window_composes_pwsh_source(rec, tmp_path):
    PsmuxMultiplexer().new_parked_window("s", "n", tmp_path, ["claude", "--resume"], "%3")

    # calls[0]: the mint; the orphan-key sweep spawns after it (own test below)
    source = _pwsh_payload(rec.calls[0][0])
    prefix_end = source.index("& 'claude' '--resume'")
    assert "Remove-Item" in source[:prefix_end]  # teammate-clear prelude first
    # A not-recognized command leaves $LASTEXITCODE unset but the source keeps
    # running, so the banner needs a fallback code that also works before pwsh 7.
    assert (
        "& 'claude' '--resume'; "
        "$ec = if ($null -eq $LASTEXITCODE) { 1 } else { $LASTEXITCODE }; "
        'Write-Host "[bmad-loop exited $ec — press enter]"; Read-Host; ' in source
    )
    # trailer: same tmux-family verbs as the POSIX one, pwsh control flow,
    # issued through the pinned psmux path (#877), quoted for its space and
    # apostrophe. The read is session-scoped and keyed by the window id the
    # trailer probes for itself (#310) — `-wqv` is dead here.
    mux = "& " + psmux_backend._pwsh_quote(PINNED_PSMUX)
    assert "-wqv" not in source
    assert (
        f'$wid = "$({mux} display-message -p -t $env:TMUX_PANE'
        " '#{window_id}' 2>$null)\".Trim(); " in source
    )
    assert "if ($wid) { " in source
    # Derived, not hardcoded: the trailer must compose the same key
    # _scoped_option_key mints, and the splice only works because $wid (`@N`)
    # supplies the marker's trailing `@` — pin both halves of that coupling.
    marker = PsmuxMultiplexer._SCOPE_MARKER
    assert marker.endswith("@")
    assert f"$key = '%3{marker[:-1]}' + $wid; " in source
    assert f'$ret = "$({mux} show-options -qv $key 2>$null)".Trim(); ' in source
    assert f"if ($ret -eq 'detach') {{ {mux} detach-client 2>$null }}" in source
    assert f"{mux} switch-client -t $ret 2>$null" in source
    assert f"{mux} switch-client -l 2>$null" in source
    assert f"{mux} set-option -u $key 2>$null" in source
    # Every psmux call is the pinned one: none rides the pane's PATH.
    trailer = source[source.index("$wid = ") :]
    assert trailer.count(mux) == 6
    assert re.search(r"\bpsmux ", trailer) is None


def test_trailer_pins_the_psmux_which_resolves(monkeypatch, tmp_path):
    # The real resolver: the absolute path `available` admits the backend on,
    # whatever the pane's own PATH would find.
    monkeypatch.setattr(PsmuxMultiplexer, "_psmux_path", _REAL_PSMUX_PATH)
    found = str(tmp_path / "it's a dir" / "psmux.exe")
    monkeypatch.setattr(
        psmux_backend.shutil, "which", lambda name: found if name == "psmux" else None
    )
    trailer = PsmuxMultiplexer()._parked_trailer("@r")
    pinned = "& " + psmux_backend._pwsh_quote(found) + " "
    assert "''s a dir" in pinned
    assert trailer.count(pinned) == 6


def test_trailer_falls_back_to_the_bare_name_when_psmux_does_not_resolve(monkeypatch):
    # No refusal: the call operator on the bare name is today's PATH lookup.
    monkeypatch.setattr(PsmuxMultiplexer, "_psmux_path", _REAL_PSMUX_PATH)
    monkeypatch.setattr(psmux_backend.shutil, "which", lambda name: None)
    trailer = PsmuxMultiplexer()._parked_trailer("@r")
    assert trailer.count("& 'psmux' ") == 6


# ------------------------------------------------------------------ pipe_pane


# The path shapes the sidecar could not carry: an apostrophe (doubled by
# _pwsh_quote), a space and `$`/backtick interpolation syntax. All three ride
# inside the base64 now, so they are one parametrization rather than a refusal.
@pytest.mark.parametrize("name", ["win's.log", "my run.log", "$name`x.log"])
def test_pipe_pane_ships_the_sink_as_an_encoded_flag_transport(rec, tmp_path, name):
    log = tmp_path / name
    PsmuxMultiplexer().pipe_pane("@1", log)

    assert len(rec.calls) == 1
    # No `-o`: it toggles a pipe a user's config hook already opened off and
    # opens none, so the run log stays empty; without it the pipe is replaced
    # (#947).
    assert rec.argv[:4] == ["psmux", "pipe-pane", "-t", "@1"]
    assert "-o" not in rec.argv
    # One command string, a call-operator line for psmux's PowerShell sink
    # shell: the pinned pwsh path holds a space, so it travels quoted (#863).
    assert len(rec.argv) == 5
    sink = _pwsh_payload(rec.argv)
    # byte-exact raw stream copy (no console decode / re-encode / CRLF mangling),
    # flushed per chunk so the live tail sees bytes incrementally
    quoted = str(log).replace(chr(39), chr(39) * 2)
    assert f"[System.IO.File]::Open('{quoted}', 'Append', 'Write', 'Read')" in sink
    assert "$in.Read($buf, 0, $buf.Length)" in sink
    assert "$out.Flush()" in sink
    # nothing is written beside the log any more
    assert list(tmp_path.iterdir()) == []


def test_pipe_pane_swallows_failure_with_warning(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(tmux_base.subprocess, "run", _RecordRun(returncode=1, stderr="gone"))
    assert PsmuxMultiplexer().pipe_pane("@1", tmp_path / "log") is None
    assert "pipe-pane log capture failed" in capsys.readouterr().err


def test_pipe_pane_warns_without_spawning_on_an_unencodable_log_path(rec, capsys, tmp_path):
    # A lone surrogate (surrogateescape filesystem decoding) fails the UTF-16LE
    # encode inside _shell_wrap BEFORE _tmux ever runs — warn-never-raise must
    # hold there too, not only for the TmuxError arm.
    assert PsmuxMultiplexer().pipe_pane("@1", tmp_path / "x\ud800.log") is None
    assert rec.calls == []
    assert "pipe-pane log capture failed" in capsys.readouterr().err


# ------------------------------------------------------------------ selection


def test_available_requires_psmux_pwsh_and_supported_version(monkeypatch):
    # Only psmux + pwsh may be probed — a tmux drop-in is deliberately not
    # required, so a which() stub answering for anything else must not matter.
    monkeypatch.setattr(
        psmux_backend.shutil,
        "which",
        lambda name: f"C:\\bin\\{name}.exe" if name in ("psmux", "pwsh") else None,
    )
    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.4.0")
    assert PsmuxMultiplexer().available() is True

    # 3.3.8 and older are refused: 3.3.6 force-kills recycled PIDs on teardown,
    # 3.3.7 lacks the fixes this backend's verbs assume, and 3.3.8 unsets a key
    # on a `-`-leading value (psmux/psmux#583).
    for refused in ("3.3.8", "3.3.7", "3.3.6"):
        monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self, v=refused: f"tmux {v}")
        assert PsmuxMultiplexer().available() is False

    # multi-digit segments compare numerically, not lexicographically
    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.10.0")
    assert PsmuxMultiplexer().available() is True
    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 10.0")
    assert PsmuxMultiplexer().available() is True

    # a suffixed newer release still clears the strictly-greater gate; a
    # suffixed refused one still fails it (the suffix is not read at all)
    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.3.9-rc0")
    assert PsmuxMultiplexer().available() is True

    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.3.8-rc0")
    assert PsmuxMultiplexer().available() is False

    # a two-part compat version (tmux's own format) reads as patch 0
    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.4")
    assert PsmuxMultiplexer().available() is True

    monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self: "tmux 3.3")
    assert PsmuxMultiplexer().available() is False

    # unidentifiable version fails closed
    for garbled in (None, "", "tmux next-3.4", "psmux 9.9.9"):
        monkeypatch.setattr(PsmuxMultiplexer, "version", lambda self, v=garbled: v)
        assert PsmuxMultiplexer().available() is False


def test_available_composes_real_version_probe(monkeypatch):
    # End-to-end through the real version() seam (no version() stub): the gate
    # must survive `psmux -V` composition, including trailing-newline stripping.
    monkeypatch.setattr(
        psmux_backend.shutil,
        "which",
        lambda name: f"C:\\bin\\{name}.exe" if name in ("psmux", "pwsh") else None,
    )
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"C:\\bin\\{name}.exe")
    rec = _RecordRun(stdout="tmux 3.4.0\n")
    monkeypatch.setattr(tmux_base.subprocess, "run", rec)
    assert PsmuxMultiplexer().available() is True
    assert rec.argv == ["psmux", "-V"]


def test_available_parses_the_gate_out_of_a_real_two_line_probe(monkeypatch):
    # psmux -V really prints two lines. version() folds them (#321), and the
    # gate reads the compat segment out of the fold — if a future change ever
    # puts psmux's own line first, this fails instead of silently reporting the
    # backend unavailable and taking psmux off Windows with no diagnostic.
    # One stub, not two: psmux_backend.shutil IS tmux_base.shutil (both plain
    # `import shutil`), so a second setattr would silently replace the first and
    # leave available()'s psmux+pwsh probe unexercised. This one answers for the
    # three binaries both layers ask about and refuses everything else.
    monkeypatch.setattr(
        psmux_backend.shutil,
        "which",
        lambda name: f"C:\\bin\\{name}.exe" if name in ("psmux", "pwsh", "tmux") else None,
    )

    for release, expected in (("3.4.0", True), ("3.3.8", False)):
        rec = _RecordRun(stdout=f"tmux {release}\npsmux {release} (66cf613 2026-08-18)\n")
        monkeypatch.setattr(tmux_base.subprocess, "run", rec)
        mux = PsmuxMultiplexer()
        assert mux.available() is expected
        # The fold reached the gate whole — both segments, one line.
        assert mux.version() == f"tmux {release}; psmux {release} (66cf613 2026-08-18)"


def test_available_caches_version_gate_per_instance(monkeypatch):
    monkeypatch.setattr(
        psmux_backend.shutil,
        "which",
        lambda name: f"C:\\bin\\{name}.exe" if name in ("psmux", "pwsh") else None,
    )
    calls = 0

    def probe(self):
        nonlocal calls
        calls += 1
        return "tmux 3.4.0"

    monkeypatch.setattr(PsmuxMultiplexer, "version", probe)
    mux = PsmuxMultiplexer()
    assert mux.available() is True
    assert mux.available() is True
    assert calls == 1  # repeated polls must not respawn the version query


def test_available_missing_binary_short_circuits_version_probe(monkeypatch):
    def no_probe(self):
        raise AssertionError("version() must not spawn when a binary is missing")

    monkeypatch.setattr(PsmuxMultiplexer, "version", no_probe)
    for absent in ("pwsh", "psmux"):
        monkeypatch.setattr(
            psmux_backend.shutil, "which", lambda name, a=absent: None if name == a else "x"
        )
        assert PsmuxMultiplexer().available() is False


def test_registry_selects_psmux_when_forced(monkeypatch):
    monkeypatch.setenv("BMAD_LOOP_MUX_BACKEND", "psmux")
    get_multiplexer.cache_clear()
    try:
        assert isinstance(get_multiplexer(), PsmuxMultiplexer)
    finally:
        get_multiplexer.cache_clear()  # don't leak the forced pick to other tests


# ------------------------------------------ PowerShell floor (#861)
# Before 7.3, PowerShell's native-command builder corrupts the argv _join_argv
# hands it, so every window launch probes the pwsh version and refuses below
# the floor before psmux is asked to mint anything. The live module carries the
# runtime half (the probe pointed at a real Windows PowerShell 5.1).


def _pwsh_floor_fake(monkeypatch, reported: str) -> list[list[str]]:
    """Answer the pwsh probe with ``reported`` and ``psmux -V`` with an admitted
    build; record every spawn. The conftest seed is dropped, so the probe runs."""
    calls: list[list[str]] = []

    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[0] == PINNED_PWSH:
            out = reported + "\n"
        else:
            out = "tmux 3.4.0\npsmux 3.4.0\n" if argv[1:] == ["-V"] else "@2\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(psmux_backend, "_PWSH_VERSIONS", {})
    return calls


# A parked engine's argv as the TUI composes it, carrying the one root shape
# PowerShell older than 7.3 corrupts: whitespace and a trailing backslash.
_PARKED_ENGINE_ARGV = ["prog", "--state-root=" + r"\\srv\my share" + "\\", "run"]


def _launches(mux: PsmuxMultiplexer, tmp_path):
    return {
        "new_window": lambda: mux.new_window("s", "n", tmp_path, {}, "prog"),
        "new_parked_window": lambda: mux.new_parked_window(
            "s", "n", tmp_path, _PARKED_ENGINE_ARGV, "@r"
        ),
    }


@pytest.mark.parametrize("forced", [False, True], ids=["automatic", "forced"])
def test_every_launch_refuses_powershell_older_than_7_3(monkeypatch, tmp_path, forced):
    calls = _pwsh_floor_fake(monkeypatch, "7.2.19")
    monkeypatch.setattr(psmux_backend.shutil, "which", lambda name: "x")
    if forced:
        monkeypatch.setenv("BMAD_LOOP_MUX_BACKEND", "psmux")
    else:
        monkeypatch.delenv("BMAD_LOOP_MUX_BACKEND", raising=False)
    get_multiplexer.cache_clear()
    try:
        with monkeypatch.context() as m:
            m.setattr(multiplexer.sys, "platform", "win32")
            mux = get_multiplexer()
    finally:
        get_multiplexer.cache_clear()
    assert isinstance(mux, PsmuxMultiplexer)
    # The selection really took the named path: automatic selection ran
    # available()'s `psmux -V`, a forced one skipped it.
    assert (["psmux", "-V"] in calls) is not forced
    for name, launch in _launches(mux, tmp_path).items():
        with pytest.raises(TmuxError, match=r"PowerShell 7\.3 or later.*'7\.2\.19'.*upgrade pwsh"):
            launch()
        assert all(argv[:2] != ["psmux", "new-window"] for argv in calls), name
    # Probed once for the process, not once per launch.
    assert [argv[0] for argv in calls].count(PINNED_PWSH) == 1


@pytest.mark.parametrize("reported", ["7.3.0", "7.10.1", "7.6.0-preview.4"])
def test_launch_admits_powershell_7_3_or_later(monkeypatch, tmp_path, reported):
    calls = _pwsh_floor_fake(monkeypatch, reported)
    for name, launch in _launches(PsmuxMultiplexer(), tmp_path).items():
        minted = len([argv for argv in calls if argv[:2] == ["psmux", "new-window"]])
        launch()
        launched = [argv for argv in calls if argv[:2] == ["psmux", "new-window"]]
        assert len(launched) == minted + 1, name
        assert "& 'prog'" in _pwsh_payload(launched[-1]), name


def test_launch_refuses_windows_powershell_5_1(monkeypatch, tmp_path):
    calls = _pwsh_floor_fake(monkeypatch, "5.1.26100.9444")
    with pytest.raises(TmuxError, match=r"'5\.1\.26100\.9444'.*upgrade pwsh to 7.3 or later"):
        PsmuxMultiplexer().new_window("s", "n", tmp_path, {}, "prog")
    assert all(argv[0] == PINNED_PWSH for argv in calls)


@pytest.mark.parametrize(
    "reported",
    ["", "not a version", "7.3garbage", "7.6.6 extra", "v7.6.6", "7", "7.6.6-", "7.6.6\n7.2.0"],
)
def test_launch_refuses_an_unreadable_powershell_version(monkeypatch, tmp_path, reported):
    """The whole answer must be a version: a valid prefix with anything after
    it, or a second line, is not one — and never reads as admitted."""
    calls = _pwsh_floor_fake(monkeypatch, reported)
    with pytest.raises(TmuxError, match="could not read the pwsh version: unrecognized answer"):
        PsmuxMultiplexer().new_window("s", "n", tmp_path, {}, "prog")
    assert all(argv[0] == PINNED_PWSH for argv in calls)


def test_new_session_refuses_powershell_older_than_7_3(monkeypatch, tmp_path):
    """The initial window of a new session runs psmux's default shell, so
    session creation is gated like every other window launch."""
    calls = _pwsh_floor_fake(monkeypatch, "7.2.19")
    with pytest.raises(TmuxError, match=r"'7\.2\.19'.*upgrade pwsh"):
        PsmuxMultiplexer().new_session("s", tmp_path)
    assert all(argv[0] == PINNED_PWSH for argv in calls)


def test_every_window_source_opts_into_standard_argument_passing(rec, tmp_path):
    """Under the default Windows mode, PowerShell 7.3+ still builds a batch
    launcher's command line the legacy way; the source opts out first. The
    runtime half is in test_psmux_live (real pwsh, a .cmd launcher)."""
    mux = PsmuxMultiplexer()
    mux.new_window("s", "n", tmp_path, {}, "prog")
    mux.new_parked_window("s", "n", tmp_path, ["prog"], "@r")
    launches = [argv for argv, _ in rec.calls if argv[1] == "new-window"]
    assert len(launches) == 2
    for argv in launches:
        assert _pwsh_payload(argv).startswith("$PSNativeCommandArgumentPassing = 'Standard'; ")


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError(2, "not found", "pwsh"),
        subprocess.TimeoutExpired("pwsh", 30),
        subprocess.CompletedProcess(["pwsh"], 1, stdout="7.6.0\n", stderr="boom"),
    ],
    ids=["missing", "timeout", "nonzero-exit"],
)
def test_a_pwsh_probe_that_fails_raises_and_is_retried(monkeypatch, tmp_path, failure):
    spawned: list[list[str]] = []

    def failing(argv, **kwargs):
        spawned.append(argv)
        if isinstance(failure, BaseException):
            raise failure
        return failure

    monkeypatch.setattr(tmux_base.subprocess, "run", failing)
    monkeypatch.setattr(psmux_backend, "_PWSH_VERSIONS", {})
    mux = PsmuxMultiplexer()
    for _ in range(2):
        with pytest.raises(TmuxError, match="could not read the pwsh version"):
            mux.new_window("s", "n", tmp_path, {}, "prog")
    assert [argv[0] for argv in spawned] == [PINNED_PWSH, PINNED_PWSH]
    assert psmux_backend._PWSH_VERSIONS == {}


def test_launch_probes_and_runs_the_same_resolved_pwsh(monkeypatch, tmp_path):
    """The probe and the window run one absolute path, resolved on this
    process's PATH, so the psmux server's PATH never picks the window's pwsh
    (#863). Resolved per launch: a PATH change is probed afresh."""
    monkeypatch.setattr(PsmuxMultiplexer, "_pwsh_path", _REAL_PWSH_PATH)
    calls: list[list[str]] = []

    def fake(argv, **kwargs):
        calls.append(argv)
        out = "7.6.6\n" if argv[0] != "psmux" else "@2\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(psmux_backend, "_PWSH_VERSIONS", {})
    mux = PsmuxMultiplexer()
    for found in ("first-pwsh.exe", "second-pwsh.exe"):
        monkeypatch.setattr(
            psmux_backend.shutil,
            "which",
            lambda name, found=found: found if name == "pwsh" else None,
        )
        pinned = os.path.abspath(found)
        del calls[:]
        mux.new_window("s", "n", tmp_path, {}, "prog")
        probe, clients, launch = calls
        assert probe[0] == pinned
        assert clients[:2] == ["psmux", "display-message"]  # the watched-session read
        assert launch[:2] == ["psmux", "new-window"]
        _pwsh_payload(launch, pinned)
    assert set(psmux_backend._PWSH_VERSIONS) == {
        os.path.abspath("first-pwsh.exe"),
        os.path.abspath("second-pwsh.exe"),
    }


@pytest.mark.parametrize(
    ("answer", "selected"),
    [("1|s\n", True), ("0|s\n", False), ("1|other\n", False), ("\n", False)],
    ids=["watched", "unwatched", "another-servers-session", "unreadable"],
)
def test_new_window_follows_a_watched_session_by_its_own_count(
    monkeypatch, tmp_path, capsys, answer, selected
):
    """psmux reads the attached count through _attached_clients, which refuses
    an answer naming another server's session: a duplicated registry entry
    must not select a window here for a client attached over there. A count
    that cannot be read (refused or malformed) is warned on stderr, unlike the
    switch_client verdict's silent None."""
    monkeypatch.setattr(PsmuxMultiplexer, "_pwsh_path", _REAL_PWSH_PATH)
    monkeypatch.setattr(
        psmux_backend.shutil, "which", lambda name: "pwsh.exe" if name == "pwsh" else None
    )
    monkeypatch.setattr(psmux_backend, "_PWSH_VERSIONS", {})
    calls: list[list[str]] = []

    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[0] != "psmux":
            out = "7.6.6\n"
        elif argv[1] == "display-message":
            out = answer
        else:
            out = "@2 %4\n" if argv[1] == "new-window" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    assert PsmuxMultiplexer().new_window("s", "n", tmp_path, {}, "prog") == "s:@2"
    selects = [argv for argv in calls if argv[:2] == ["psmux", "select-window"]]
    assert selects == ([["psmux", "select-window", "-t", "=s:@2"]] if selected else [])
    warned = "could not read the attached-client count of s" in capsys.readouterr().err
    assert warned is answer.startswith(("1|other", "\n"))


def test_every_launch_refuses_a_pwsh_that_does_not_resolve(monkeypatch, tmp_path):
    """No pwsh on PATH is refused before psmux mints anything, as an
    unreadable version is — never launched by bare name for the server's PATH
    to pick."""
    monkeypatch.setattr(PsmuxMultiplexer, "_pwsh_path", _REAL_PWSH_PATH)
    monkeypatch.setattr(psmux_backend.shutil, "which", lambda name: None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        tmux_base.subprocess,
        "run",
        lambda argv, **kwargs: spawned.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    mux = PsmuxMultiplexer()
    launches = {**_launches(mux, tmp_path), "new_session": lambda: mux.new_session("s", tmp_path)}
    for name, launch in launches.items():
        with pytest.raises(TmuxError, match=r"pwsh not found on PATH.*PowerShell 7\.3"):
            launch()
        assert spawned == [], name


# ------------------------------------------ TUI-side qualified window ids (#291)
# The launcher/prune surfaces hand ids around from a process that is usually
# OUTSIDE any pane, where a bare `@N` resolves through the most-recent-session
# fallback instead of the session that minted it. kill-window on such an id is
# destructive against the wrong server, so parked_window, the `window_id`
# columns of list_windows, and current_window_id all carry `session:@N`, and
# every `-t` consumer replays that form verbatim.


def _rows_fake(monkeypatch, rows: str, *, new_window_id: str = "@2\n"):
    """Script list-windows to emit tab-separated -F rows (and new-window an id)."""

    def fake(argv, **kwargs):
        out = new_window_id if argv[1] == "new-window" else rows
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        ("ctl", "ctl:@2"),
        # Same #221 rule the engine-side mint follows: `a:b:@2` would split at the
        # wrong colon, so the id stays bare rather than becoming a wrong target.
        ("a:b", "@2"),
    ],
    ids=["session-qualified", "colon-session-bare"],
)
def test_parked_window_degrades_on_colon_session(monkeypatch, tmp_path, session, expected):
    _window_fake(monkeypatch)
    win = PsmuxMultiplexer().new_parked_window(session, "run-x", tmp_path, ["prog"], "@ret")
    assert win == expected


def test_qualified_window_id_degrades_on_empty_session():
    # An empty session name would compose ":@2", which current_window_id parses
    # back to the bare "@2" — the two sides of the prune comparison must degrade
    # together, so the compose side degrades too.
    assert PsmuxMultiplexer()._qualified_window_id("", "@2") == "@2"


def test_parked_window_without_an_id_raises(monkeypatch, tmp_path):
    # An exit-0 new-window that prints no id created no window: raise rather
    # than hand start_detached "" (or forge "ctl:" out of it).
    # Ablation: drop the base's _require_window_id call and this returns "".
    _window_fake(monkeypatch, new_window_id="")
    with pytest.raises(TmuxError, match=r"new-window -n 'r' in session 'ctl'"):
        PsmuxMultiplexer().new_parked_window("ctl", "r", tmp_path, ["p"], "@ret")


def test_list_windows_qualifies_only_the_window_id_column(monkeypatch):
    _rows_fake(monkeypatch, "@1\tshell\n@2\trun-x\n")
    rows = PsmuxMultiplexer().list_windows("ctl", ["window_id", "window_name"])
    assert rows == [("ctl:@1", "shell"), ("ctl:@2", "run-x")]


def test_list_windows_without_id_column_is_untouched(monkeypatch):
    # A names-only listing must pass through unrewritten.
    _rows_fake(monkeypatch, "shell\nrun-x\n")
    assert PsmuxMultiplexer().list_windows("ctl", ["window_name"]) == [("shell",), ("run-x",)]


_CURRENT_FMT = "#{session_name}:#{window_id}"


def test_current_window_id_is_session_qualified(monkeypatch):
    _probe_fake(monkeypatch, {_CURRENT_FMT: (0, "ctl:@2\n")})
    assert PsmuxMultiplexer().current_window_id() == "ctl:@2"


def test_current_window_id_matches_list_windows_form(monkeypatch):
    # The load-bearing symmetry: the prune candidate scan skips its own window by
    # comparing these two values. Qualify one side only and the scan stops
    # recognizing itself — a prune from inside a ctl window kills that window.
    _probe_fake(monkeypatch, {_CURRENT_FMT: (0, "ctl:@2\n")})
    mux = PsmuxMultiplexer()
    current = mux.current_window_id()
    _rows_fake(monkeypatch, "@1\tshell\n@2\trun-x\n")
    assert current in [row[0] for row in mux.list_windows("ctl", ["window_id", "window_name"])]


def test_current_window_id_resolves_session_and_id_in_one_probe(monkeypatch):
    # Two probes would open a gap where the id resolves and the session does not.
    # There is no safe answer in that gap — list_windows qualifies its rows from
    # the session it was PASSED, so they stay qualified whatever a probe here
    # says, and a bare id can never equal one: the prune would stop excluding its
    # own window and kill it. One expansion yields both parts or neither.
    recorder = _RecordRun(stdout="ctl:@2\n")
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setattr(tmux_base.subprocess, "run", recorder)
    assert PsmuxMultiplexer().current_window_id() == "ctl:@2"
    assert len(recorder.calls) == 1
    assert recorder.argv[1:] == ["display-message", "-p", "-t", "%9", _CURRENT_FMT]


def test_current_window_id_none_outside_mux(monkeypatch):
    # Not inside psmux: the probe is skipped entirely rather than answering for
    # some other client's session.
    monkeypatch.delenv("TMUX", raising=False)
    rec = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", rec)
    assert PsmuxMultiplexer().current_window_id() is None
    assert rec.calls == []


def test_display_message_pins_probe_to_the_calling_pane(monkeypatch):
    # A target-less display-message resolves the server's *active* window on
    # psmux, answering for a foreign window whenever the caller's window is not
    # focused (gh-669) — every probe must carry `-t $TMUX_PANE`.
    recorder = _RecordRun(stdout="%4\n")
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setattr(tmux_base.subprocess, "run", recorder)
    assert PsmuxMultiplexer().current_pane_id() == "%4"
    assert len(recorder.calls) == 1  # the pinned probe, and nothing unpinned
    assert recorder.argv[1:] == ["display-message", "-p", "-t", "%4", "#{pane_id}"]


def test_display_message_unpinnable_probe_is_refused(monkeypatch):
    # TMUX set but TMUX_PANE unset: the probe cannot be pinned, and an
    # unpinnable probe would answer for whichever window is active — None
    # without spawning, never a target-less display-message (gh-669).
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    rec = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", rec)
    assert PsmuxMultiplexer().current_window_id() is None
    assert rec.calls == []


def test_display_message_non_pane_shaped_tmux_pane_is_refused(monkeypatch):
    # Measured on 3.3.8: an `@N`-shaped (or live-session-name) target resolves
    # rc=0 to the ACTIVE window — a foreign answer the rc cannot catch, unlike
    # plain garbage, which fails closed at rc!=0 — so a TMUX_PANE that is not
    # pane-shaped must never reach `-t` (gh-669).
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.setenv("TMUX_PANE", "@3")
    rec = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", rec)
    assert PsmuxMultiplexer().current_window_id() is None
    assert rec.calls == []


def test_display_message_none_outside_mux_even_with_pane_var(monkeypatch):
    # The base's TMUX guard survives the override: a stale TMUX_PANE in the
    # environment of a plain shell must not conjure an "inside psmux" answer.
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_PANE", "%4")
    rec = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", rec)
    assert PsmuxMultiplexer().current_pane_id() is None
    assert rec.calls == []


@pytest.mark.parametrize(
    "exc", [subprocess.TimeoutExpired(["psmux"], 30), FileNotFoundError("psmux")]
)
def test_display_message_transport_fault_warns(monkeypatch, capsys, exc):
    # DW-463: the pinned probe could not be asked. None stays the answer, but
    # inside psmux it reads as "not attached" (return_attached_client goes
    # ATTENDED on it), so the fault says so. Ablation: drop the warning in
    # PsmuxMultiplexer._display_message and this fails.
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.setenv("TMUX_PANE", "%4")

    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert PsmuxMultiplexer().current_pane_id() is None
    err = capsys.readouterr().err
    assert err.startswith("warning: psmux display-message #{pane_id} failed: ")
    assert type(exc).__name__ in err


def test_display_message_answers_stay_silent(monkeypatch, capsys):
    # The unpinnable, non-pane-shaped and dead-pane Nones are answers: no
    # warning for any of them (DW-463 warns on the transport arm only).
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")
    monkeypatch.setattr(tmux_base.subprocess, "run", _RecordRun(returncode=1))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    assert PsmuxMultiplexer().current_pane_id() is None
    monkeypatch.setenv("TMUX_PANE", "@3")
    assert PsmuxMultiplexer().current_pane_id() is None
    monkeypatch.setenv("TMUX_PANE", "%4")  # pinned, but the pane is dead: rc 1
    assert PsmuxMultiplexer().current_pane_id() is None
    assert capsys.readouterr().err == ""


def test_current_window_id_bare_on_colon_session(monkeypatch):
    # `a:b:@2` cannot be split back at the right colon, so it degrades to the
    # bare id — and list_windows("a:b", ...) degrades its rows identically, so
    # the prune comparison still lines up.
    _probe_fake(monkeypatch, {_CURRENT_FMT: (0, "a:b:@2\n")})
    mux = PsmuxMultiplexer()
    assert mux.current_window_id() == "@2"
    _rows_fake(monkeypatch, "@2\trun-x\n")
    assert mux.list_windows("a:b", ["window_id", "window_name"]) == [("@2", "run-x")]


def test_current_window_id_none_on_unparseable_probe(monkeypatch):
    # A probe that did not answer a window id is not a target; composing one from
    # the fragment would aim a later kill somewhere unintended.
    for answer in ("ctl:\n", "ctl:notanid\n", ":\n", "ctl:@\n"):
        _probe_fake(monkeypatch, {_CURRENT_FMT: (0, answer)})
        assert PsmuxMultiplexer().current_window_id() is None, answer


@pytest.mark.parametrize("target", ["ctl:@3", "=ctl:@3", "=ctl:run-abc"])
def test_select_window_sends_every_target_form_unrewritten(rec, target):
    # psmux 3.3.8 resolves a scoped window-id target server-side (psmux/psmux#497),
    # so the backend inherits the base verb: no index resolve, no extra listing
    # round-trip, and the qualified id this backend mints is sent verbatim.
    PsmuxMultiplexer().select_window(target)
    assert rec.argv[1:] == ["select-window", "-t", target]
    assert len(rec.calls) == 1


@pytest.mark.parametrize("target", ["ctl:@3", "=ctl:@3", "=ctl:run-a"])
def test_rename_window_inherits_the_base_verb_unrewritten(rec, target):
    # No override: psmux validates a rename-window target server-side (a miss
    # is an error, not the active window, psmux/psmux#545) and routes the
    # qualified id this backend mints to its session's server (psmux/psmux#483),
    # so the target goes out verbatim. Its rename sets the window's
    # manual_rename flag (source-read at v3.4.0), so automatic rename leaves
    # the new name alone: one spawn, no `automatic-rename off` write.
    PsmuxMultiplexer().rename_window(target, "run-b")
    assert rec.argv[1:] == ["rename-window", "-t", target, "run-b"]
    assert len(rec.calls) == 1


def test_tmux_backend_keeps_bare_tui_ids(monkeypatch, tmp_path):
    # The divergence is psmux-only: tmux ids are server-global, so qualifying
    # them would produce targets its own verbs do not accept. tmux's `-u` (#881)
    # is cleared because the shared fake reads the verb at argv[1].
    monkeypatch.setattr(TmuxMultiplexer, "_CLIENT_FLAGS", ())
    _rows_fake(monkeypatch, "@1\tshell\n")
    mux = TmuxMultiplexer()
    assert mux.new_parked_window("ctl", "run-x", tmp_path, ["prog"], "@ret") == "@2"
    assert mux.list_windows("ctl", ["window_id", "window_name"]) == [("@1", "shell")]


# ------------------------------------- per-window option channel (#310)


def _option_fake(monkeypatch, *, rows: str = "", value: str = "", rc: int = 0):
    """Record every spawn; answer list-windows with `rows` and show-options with
    `value`."""
    recorder = _RecordRun()

    def fake(argv, **kwargs):
        recorder.calls.append((argv, kwargs))
        out = rows if argv[1] == "list-windows" else value
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    return recorder


def test_set_window_option_writes_id_keyed_session_option(monkeypatch):
    # The whole point: `-w` is dead on psmux, so the write goes to session scope
    # with the window id in the KEY, routed by an explicit `-t <session>`.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_window_option("ctl:@3", "@bmad_project", "C:/p")
    assert rec_.argv[1:] == ["set-option", "-t", "ctl", "@bmad_project__blw@3", "C:/p"]
    assert "-w" not in rec_.argv


def test_set_window_option_resolves_a_name_token(monkeypatch):
    # set_return_pane passes `=session:<window-name>`, not an id — the channel
    # has to resolve it or the return target is recorded under no window at all.
    rec_ = _option_fake(monkeypatch, rows="@1\tshell\n@4\trun-abc\n")
    PsmuxMultiplexer().set_window_option("=ctl:run-abc", "@bmad_return_pane", "=ctl:%7")
    assert rec_.calls[0][0][1] == "list-windows"
    assert rec_.argv[1:] == ["set-option", "-t", "ctl", "@bmad_return_pane__blw@4", "=ctl:%7"]


def test_set_window_option_value_with_spaces_stays_one_argv_element(monkeypatch):
    # The transport gate is the general contract for every `@` option value: a
    # spaced value clears it via client quoting, and the channel must still pass
    # it as one argv element.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_window_option("ctl:@2", "@bmad_project", r"C:\Users\Some User\p")
    assert rec_.argv[-1] == r"C:\Users\Some User\p"


def test_show_window_option_reads_the_id_keyed_session_option(monkeypatch):
    rec_ = _option_fake(monkeypatch, value="C:/p\n")
    assert PsmuxMultiplexer().show_window_option("ctl:@3", "@bmad_project") == "C:/p"
    assert rec_.argv[1:] == ["show-options", "-qv", "-t", "ctl", "@bmad_project__blw@3"]


def test_show_window_option_miss_reads_empty(monkeypatch, capsys):
    # A miss on live psmux is rc 0 + empty stdout (`-q` suppresses the line);
    # it is a real answer, so no warning.
    _option_fake(monkeypatch, value="", rc=0)
    assert PsmuxMultiplexer().show_window_option("ctl:@3", "@bmad_return_pane") == ""
    assert capsys.readouterr().err == ""


def test_show_window_option_transport_failure_warns(monkeypatch, capsys):
    # rc≠0 (dead server / bad session) is NOT a miss. The ABC read can only
    # degrade to "", but the failure must not be indistinguishable from unset.
    _option_fake(monkeypatch, value="", rc=1)
    assert PsmuxMultiplexer().show_window_option("ctl:@3", "@bmad_return_pane") == ""
    assert "failed" in capsys.readouterr().err


def test_unset_window_option_failure_warns(monkeypatch, capsys):
    # `-u` is a write: a silently failed unset leaves a live return key that
    # replays the return move when the parked window's command exits.
    rec_ = _option_fake(monkeypatch, rc=1)
    PsmuxMultiplexer().unset_window_option("ctl:@3", "@bmad_return_pane")
    assert rec_.calls  # the unset was attempted
    assert "failed" in capsys.readouterr().err


def test_unset_window_option_frees_the_key(monkeypatch):
    # `-u` genuinely removes it (user_options.remove), so a later read is
    # "unset" rather than an empty value that still occupies the map.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().unset_window_option("ctl:@3", "@bmad_return_pane")
    assert rec_.argv[1:] == ["set-option", "-u", "-t", "ctl", "@bmad_return_pane__blw@3"]


@pytest.mark.parametrize("target", ["@3", "", "run-abc"])
def test_option_verbs_refuse_an_unroutable_target(monkeypatch, capsys, target):
    # No session means no `-t`, and without `-t` psmux routes by the
    # most-recent-session fallback — the misrouting this change exists to stop.
    # Declining loudly beats writing into an arbitrary server. Both mutating
    # verbs take the same gate.
    rec_ = _option_fake(monkeypatch)
    mux = PsmuxMultiplexer()
    mux.set_window_option(target, "@bmad_project", "C:/p")
    mux.unset_window_option(target, "@bmad_project")
    assert rec_.calls == []
    assert capsys.readouterr().err.count("does not resolve") == 2
    # An unroutable target with an untransportable value warns ONCE: the scope
    # gate runs first, so the refusal never re-enters the unset verb and
    # reports a `set-option -u` the caller never issued.
    mux.set_window_option(target, "@bmad_project", "a ; b")
    err = capsys.readouterr().err
    assert err.count("does not resolve") == 1
    assert "transport" not in err
    assert rec_.calls == []


def test_set_window_option_unresolvable_name_token_warns(monkeypatch, capsys):
    # A routable session but a name no window carries (died between listing and
    # targeting): the resolve comes back empty and the write must decline, not
    # invent a key.
    rec_ = _option_fake(monkeypatch, rows="@1\tshell\n")
    PsmuxMultiplexer().set_window_option("=ctl:run-gone", "@bmad_project", "C:/p")
    assert [c[0][1] for c in rec_.calls] == ["list-windows"]
    assert "does not resolve" in capsys.readouterr().err


def test_show_window_option_unroutable_target_reads_empty_with_warning(monkeypatch, capsys):
    # "" already means "unset" to every caller, but the miss is still said out
    # loud — an unroutable target sends no verb and warns on stderr, for reads
    # the same as for writes.
    rec_ = _option_fake(monkeypatch)
    assert PsmuxMultiplexer().show_window_option("@3", "@bmad_project") == ""
    assert rec_.calls == []
    assert "does not resolve" in capsys.readouterr().err


def test_builtin_window_option_still_takes_the_w_path(monkeypatch):
    # The 14 real window options are NOT broken on psmux; only `@` names are.
    # Rewriting `automatic-rename` to `automatic-rename_3` would break a
    # working verb.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_window_option("ctl:@3", "automatic-rename", "off")
    assert rec_.argv[1:] == ["set-option", "-w", "-t", "ctl:@3", "automatic-rename", "off"]


def test_list_windows_fills_option_columns_per_window(monkeypatch):
    # `#{@bmad_project}` expands from the single per-server map, so asking psmux
    # for it hands every row the same value and the prune cannot discriminate.
    # The column is filled per window id instead, from ONE full option listing
    # (a flat extra call however many rows or `@` columns there are).
    listing = '@bmad_project__blw@2 "proj-b"\n@bmad_project__blw@3 "proj-a"\n'
    seen = []

    def fake(argv, **kwargs):
        seen.append(argv)
        if argv[1] == "list-windows":
            out = "@1\tshell\t@1\n@2\trun-x\t@2\n@3\trun-y\t@3\n"
        else:
            out = listing
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    rows = PsmuxMultiplexer().list_windows("ctl", ["window_id", "window_name", "@bmad_project"])
    assert rows == [
        ("ctl:@1", "shell", ""),  # no key in the listing = unset
        ("ctl:@2", "run-x", "proj-b"),
        ("ctl:@3", "run-y", "proj-a"),
    ]
    # the `@` field never reaches psmux's format string — that expansion is the bug
    assert "#{@bmad_project}" not in seen[0][-1]
    assert seen[0][-1] == "#{window_id}\t#{window_name}\t#{window_id}"
    assert len(seen) == 2  # the row listing + one option listing, nothing per-row


def test_list_windows_without_option_column_spawns_one_call(monkeypatch):
    # No `@` field means no per-row fill: the prune's common path must not pay
    # N extra round-trips for nothing.
    rec_ = _option_fake(monkeypatch, rows="@1\tshell\n")
    PsmuxMultiplexer().list_windows("ctl", ["window_id", "window_name"])
    assert len(rec_.calls) == 1


def test_tmux_backend_keeps_real_window_options(monkeypatch):
    # The divergence is psmux-only. tmux has genuine per-window user options, so
    # rewriting the key there would move state to a place nothing reads. tmux's
    # `-u` (#881) is cleared because the shared fake reads the verb at argv[1].
    monkeypatch.setattr(TmuxMultiplexer, "_CLIENT_FLAGS", ())
    rec_ = _option_fake(monkeypatch, value="C:/p\n")
    mux = TmuxMultiplexer()
    mux.set_window_option("ctl:@3", "@bmad_project", "C:/p")
    assert rec_.argv[1:] == ["set-option", "-w", "-t", "ctl:@3", "@bmad_project", "C:/p"]
    assert mux.show_window_option("ctl:@3", "@bmad_project") == "C:/p"
    assert rec_.argv[1:] == ["show-options", "-wqv", "-t", "ctl:@3", "@bmad_project"]


def test_kill_window_frees_only_that_windows_keys(monkeypatch):
    # Generic by the seam's `__blw@<digits>` marker: both bmad keys of @3 go;
    # @13's key (a suffix near-miss), @1's key, a foreign config option
    # (`@color_3`) and even a hand-written old-convention `@theme_@3` stay.
    # Order is kill-then-verify-then-clean: the kill fires first, the liveness
    # listing (without @3) proves it landed, then the keys are freed.
    listing = (
        '@bmad_project__blw@3 "proj-a"\n'
        '@bmad_return_pane__blw@3 "=ctl:%7"\n'
        '@bmad_project__blw@13 "proj-b"\n'
        '@bmad_project__blw@1 "proj-c"\n'
        '@color_3 "cfg"\n'
        '@theme_@3 "user"\n'
        "mouse on\n"
    )
    recorder = _RecordRun()

    def fake(argv, **kwargs):
        recorder.calls.append((argv, kwargs))
        out = {"show-options": listing, "list-windows": "@1\n@13\n"}.get(argv[1], "")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")
    assert recorder.calls[0][0][1:] == ["kill-window", "-t", "ctl:@3"]
    unset = [c[0][5] for c in recorder.calls if c[0][1] == "set-option"]
    assert sorted(unset) == ["@bmad_project__blw@3", "@bmad_return_pane__blw@3"]


def test_kill_window_name_target_resolves_scope_before_the_kill(monkeypatch):
    # A name token is only resolvable while the window lives — the scope
    # lookup must precede the kill, and the freed keys must be the resolved
    # id's, not the name's.
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "list-windows":
            # name-resolve asks for id+name; the liveness probe for ids only
            out = "@3\trun-abc\n@1\tshell\n" if "#{window_name}" in argv[-1] else "@1\n"
        elif argv[1] == "show-options":
            out = '@bmad_project__blw@3 "proj"\n'
        else:
            out = ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("=ctl:run-abc")
    verbs = [c[1] for c in calls]
    assert verbs[0] == "list-windows"  # the name resolve, before the kill
    assert verbs[1] == "kill-window"
    assert [c[5] for c in calls if c[1] == "set-option"] == ["@bmad_project__blw@3"]


def test_kill_window_sends_the_kill_when_the_scope_lookup_dies(monkeypatch):
    # Resolving a name target costs a listing round-trip, and it happens BEFORE
    # the kill (a name is unresolvable once the window is dead) — so a dead
    # probe there must not cost the kill. It cannot: the base list_windows
    # swallows transport failures to [], so the scope degrades to None and the
    # kill goes out unscoped, leaving the keys to the orphan sweep. Pinned
    # because the ordering makes the opposite reading plausible on sight.
    sent = []

    def fake(argv, **kwargs):
        if argv[1] == "list-windows":
            raise subprocess.TimeoutExpired(argv, 1)
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("=ctl:run-abc")  # must not raise
    assert [c[1] for c in sent] == ["kill-window"]


def test_kill_window_failed_kill_retains_the_keys(monkeypatch):
    # The containment flip: a kill that did not land (the window is still in
    # the liveness listing) must leave the live window its keys — a key-less
    # live window loses its project tag (prune retry degrades to the run-dir
    # fallback) and its return key (an attached client parks with no way back).
    recorder = _RecordRun()

    def fake(argv, **kwargs):
        recorder.calls.append((argv, kwargs))
        out = "@1\n@3\n" if argv[1] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")
    assert not [c for c in recorder.calls if c[0][1] in ("set-option", "show-options")]


def test_kill_window_failure_warning_reads_the_qualified_listing(monkeypatch, capsys):
    # The base's survivor probe checks membership against list_window_ids,
    # which this backend qualifies (`ctl:@3`, not the base's bare `@3`); the
    # probe must recognize the surviving window through that shape or a failed
    # psmux kill would never warn.
    def fake(argv, **kwargs):
        if argv[1] == "kill-window":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom\n")
        out = "@1\n@3\n" if argv[1] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")
    err = capsys.readouterr().err
    assert "kill-window ctl:@3 exited 1" in err
    assert "still alive" in err


def test_kill_window_failure_warning_survives_an_exact_match_target(monkeypatch, capsys):
    # Same probe, the other target shape this seam accepts: `_option_scope`
    # normalizes a leading `=`, so the survivor probe has to as well — comparing
    # the raw `=ctl:@3` against a listing of `ctl:@3` matches nothing and would
    # silence the warning on exactly the leak it exists to report.
    # Ablation: compare `target` instead of the rebuilt qualified id and this
    # fails on a missing warning while the sibling test above still passes.
    def fake(argv, **kwargs):
        if argv[1] == "kill-window":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom\n")
        out = "@1\n@3\n" if argv[1] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("=ctl:@3")
    err = capsys.readouterr().err
    assert "kill-window =ctl:@3 exited 1" in err
    assert "still alive" in err


def test_kill_window_unverifiable_liveness_retains_the_keys(monkeypatch):
    # An empty liveness listing is a failed probe, not proof of death (the ctl
    # session always keeps its shell window) — retaining beats freeing a live
    # window's keys; the launch-time orphan sweep reclaims real orphans later.
    recorder = _RecordRun()

    def fake(argv, **kwargs):
        recorder.calls.append((argv, kwargs))
        rc = 1 if argv[1] == "list-windows" else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")
    assert [c[0][1] for c in recorder.calls] == ["kill-window", "list-windows"]


def test_failed_kill_leaves_ownership_readable_for_the_prune_retry(monkeypatch):
    # The retained key is not just unswept — it must still answer a read,
    # because the prune retry re-identifies ownership through it. The fake is
    # STATEFUL on purpose: answering the read from a constant would pass even
    # with the liveness guard deleted, since a listing that never offers the key
    # leaves the cleanup nothing to free. `-qv` is the targeted read, bare `-q`
    # the full listing the cleanup sweeps.
    key = "@bmad_project__blw@3"
    store = {key: "tag-a"}

    def fake(argv, **kwargs):
        out = ""
        if argv[1] == "list-windows":
            out = "@1\n@3\n"  # the kill did not land
        elif argv[1] == "set-option" and "-u" in argv:
            store.pop(argv[-1], None)
        elif argv[1] == "show-options" and "-qv" in argv:
            out = store.get(argv[-1], "")
        elif argv[1] == "show-options":
            out = "".join(f'{k} "{v}"\n' for k, v in store.items())
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    mux = PsmuxMultiplexer()
    mux.kill_window("ctl:@3")
    assert mux.show_window_option("ctl:@3", "@bmad_project") == "tag-a"


def test_stranded_keys_after_cleanup_crash_are_reclaimed_by_the_sweep(monkeypatch):
    # The two halves of the strand-then-reclaim contract: a landed kill whose
    # key-free step dies strands the keys, and a later sweep claims them. The
    # sweep is driven directly here; parked_window's wiring to it is pinned
    # by test_parked_window_sweeps_orphan_keys.
    key = "@bmad_project__blw@3"
    state = {"healed": False}
    freed = []

    def fake(argv, **kwargs):
        if argv[1] == "show-options":
            if not state["healed"]:
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 0, stdout=f"{key} tag-a\n", stderr="")
        if argv[1] == "list-windows":
            return subprocess.CompletedProcess(argv, 0, stdout="@1\n", stderr="")
        if argv[1] == "set-option" and "-u" in argv:
            freed.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    mux = PsmuxMultiplexer()
    mux.kill_window("ctl:@3")  # kill lands, then the key listing dies
    assert not freed
    state["healed"] = True
    mux._sweep_orphan_keys("ctl")
    assert freed == [key]


def test_kill_window_cleanup_failure_never_fails_the_kill(monkeypatch):
    # The key listing dying after a landed kill must not raise; the orphan
    # sweep reclaims the stranded keys at the next parked-window launch.
    sent = []

    def fake(argv, **kwargs):
        if argv[1] == "show-options":
            raise subprocess.TimeoutExpired(argv, 1)
        sent.append(argv)
        out = "@1\n" if argv[1] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")  # must not raise
    assert sent[0][1:] == ["kill-window", "-t", "ctl:@3"]


def test_kill_window_unlistable_options_warns_and_strands_the_keys(monkeypatch, capsys):
    # show-options rc!=0 after a verified kill is a transport failure, not "no
    # keys": nothing is freed, nothing raises, and the strand is visible.
    recorder = _RecordRun()

    def fake(argv, **kwargs):
        recorder.calls.append((argv, kwargs))
        rc = 1 if argv[1] == "show-options" else 0
        out = "@1\n" if argv[1] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")  # must not raise
    assert not [c for c in recorder.calls if c[0][1] == "set-option"]
    assert "stranded keys await the orphan sweep" in capsys.readouterr().err


def test_kill_window_unfreeable_key_warns(monkeypatch, capsys):
    # A nonzero rc from `set-option -u` IS proof the key was not freed —
    # silence would leak it for the server's life with no signal.
    def fake(argv, **kwargs):
        rc = 1 if argv[1] == "set-option" else 0
        out = {
            "list-windows": "@1\n",
            "show-options": '@bmad_project__blw@3 "proj"\n',
        }.get(argv[1], "")
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="denied")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().kill_window("ctl:@3")  # must not raise
    assert "set-option -u @bmad_project__blw@3 on ctl failed" in capsys.readouterr().err


def test_a_dead_free_round_trip_does_not_abandon_the_rest_of_the_batch(monkeypatch, capsys):
    # Every free is contained to its own key. A transport failure on key N used
    # to escape to the sweep's outer guard, which warned once and left keys
    # N+1..M stranded — one intermittent round-trip costing the whole batch.
    attempted = []

    def fake(argv, **kwargs):
        if argv[1] == "show-options":
            out = '@bmad_project__blw@7 "gone"\n@bmad_return_pane__blw@7 "%9"\n'
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        if argv[1] == "list-windows":
            return subprocess.CompletedProcess(argv, 0, stdout="@1\n", stderr="")
        if argv[1] == "set-option":
            attempted.append(argv[-1])
            if len(attempted) == 1:
                raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer()._sweep_orphan_keys("ctl")
    assert attempted == ["@bmad_project__blw@7", "@bmad_return_pane__blw@7"]
    assert "set-option -u @bmad_project__blw@7 on ctl failed" in capsys.readouterr().err


def test_kill_window_unroutable_target_skips_cleanup_but_kills(monkeypatch):
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().kill_window("@3")
    assert [c[0][1] for c in rec_.calls] == ["kill-window"]


# Shapes psmux's client argv normalizers rewrite or refuse before `set-option`
# parses its value (psmux/psmux#795): `-X=value` reads back as `-X value` with
# rc 0, and `-t…`/`--` fail rc 1, leaving a prior value in place.
_PSMUX_ARGV_SHAPES = ["-x=foo", "-a=b c", "-Z=1", "-t", "-tx", "-t=foo", "-target", "--"]
# Their measured neighbours, which psmux 3.4.0 stores verbatim: the refusal must
# not widen to them.
_DASH_SAFE_CONTROLS = ["-1=x", "--x=y", "-x=", "-a="]


@pytest.mark.parametrize(
    "value",
    [
        'x"y',  # `"`: _scoped_options strips ONE surrounding pair, so it corrupts the read
        'x " y',  # same, spaced
        "bad\nline",  # the listing is parsed line-by-line — a break splits the value
        "bad\rline",  # splitlines() cuts on `\r` too, not just `\n`
        "",  # empty write is a silent server-side no-op; unset exists for this
        " C:\\p x",  # leading space survives the wire but this backend's reads strip
        "C:\\p x ",  # trailing space, same round-trip loss
        # Edge whitespace of any kind is not a wire property: this backend's own
        # reads `.strip()`/`.Trim()`, and both strip Unicode whitespace, so an edge
        # NBSP or tab reads back short exactly as an edge ASCII space does.
        # Interior whitespace is fine. An all-whitespace value is the degenerate
        # case \u2014 it strips to "", i.e. the empty write the gate refuses outright.
        "\u00a0lead",
        "trail\u00a0",
        "\tlead",
        "trail\t",
        " lead",
        "trail ",
        "   ",
        *_PSMUX_ARGV_SHAPES,
    ],
)
def test_set_window_option_refuses_untransportable_values(monkeypatch, capsys, value):
    # What survives the wire on 3.3.8 is not the whole story: the READ half is
    # ours, and a `"`, a line break or edge whitespace still cannot come back
    # verbatim. A corrupted stored tag never equals project_tag again — the
    # window turns silently unprunable — so refuse loudly instead of storing
    # garbage. The refusal also frees any prior value: a refused REwrite must
    # read as unset, not replay the stale value (e.g. an old parked return
    # target).
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_window_option("ctl:@3", "@bmad_project", value)
    assert [c[0][1:4] for c in rec_.calls] == [["set-option", "-u", "-t"]]
    assert "transport" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [
        "a; b",
        "C:\\Users\\O'Brien Files\\proj",
        "C:\\Users\\O'Brien\\dev",  # spaceless `'` — no longer a quote opener
        "a;b",  # unspaced `;` (psmux/psmux#499)
        "a ; b",  # standalone `;` token — the chain splitter is quote-aware now
        "a \\; b",  # and its `\;` sibling
        "\\\\srv\\share My Proj",  # spaced UNC — `\\` no longer collapses (#547)
        "C:\\dir with space\\",  # trailing `\` no longer eats the closing quote
        "x\u00a0y",  # non-ASCII whitespace no longer splits server-side (#536)
        "-u",  # a `-`-leading value is stored, not read as a flag (psmux/psmux#583)
        "-flag",
        *_DASH_SAFE_CONTROLS,
    ],
)
def test_set_window_option_accepts_wire_safe_values(monkeypatch, value):
    # Every ordinary Windows path shape 3.3.8 carries verbatim MUST pass: a
    # gate still refusing them would silently untag apostrophed, UNC, spaced
    # and trailing-separator project directories.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_window_option("ctl:@3", "@bmad_project", value)
    assert rec_.argv[-1] == value


def test_set_window_option_write_failure_warns(monkeypatch, capsys):
    # A tag that silently failed to land re-opens the mis-scoped prune: the
    # window reads as untagged and falls into the run-dir fallback.
    rec_ = _option_fake(monkeypatch, rc=1)
    PsmuxMultiplexer().set_window_option("ctl:@3", "@bmad_project", "C:/p")
    assert rec_.calls  # the write was attempted
    assert "failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [
        'C:\\a"b\\proj',  # `"` cannot survive the listing's one-quote-pair strip
        "bad\nline",  # the listing is parsed line-by-line
        "",  # an empty write is a silent server-side no-op
        *_PSMUX_ARGV_SHAPES,
    ],
)
def test_set_session_option_refuses_untransportable_values(monkeypatch, capsys, value):
    # Same gate as the window channel, on a write that was ungated before #320.
    # Refusing leaves the option unset, which the prune's run-dir fallback
    # handles correctly — a corrupted tag would strand the session forever.
    # The refusal FREES the key instead of just returning: the server loads the
    # user's psmux config, so the name can arrive pre-seeded, and a surviving
    # foreign value would read back as a real non-matching tag.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_session_option("bmad-loop-x", "@bmad_project", value)
    assert [c[0][1:5] for c in rec_.calls] == [["set-option", "-u", "-t", "bmad-loop-x"]]
    assert rec_.argv[-1] == "@bmad_project"  # the key, never the rejected value
    assert "transport" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [
        "C:\\my proj\\app",  # spaced
        "C:\\app",  # unspaced
        "\\\\srv\\share\\app",  # unspaced UNC
        "C:\\Users\\O'Brien Files\\proj",  # spaced `'`
        "C:\\a ; b\\proj",  # `;` tokens no longer split the value (psmux/psmux#499)
        "C:\\projects\\my proj\\",  # trailing `\` no longer eats the closing quote
        "\\\\srv\\share name\\proj",  # spaced UNC — `\\` no longer collapses (#547)
        "C:\\Users\\O'Brien\\proj",  # unspaced `'` no longer opens a quote
        "-u",  # a `-`-leading value is stored, not read as a flag (psmux/psmux#583)
        *_DASH_SAFE_CONTROLS,
    ],
)
def test_set_session_option_accepts_transportable_values(monkeypatch, value):
    # All round-trip unchanged on the supported psmux; a gate that refused
    # them would untag ordinary Windows project paths.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_session_option("bmad-loop-x", "@bmad_project", value)
    assert rec_.argv[1:] == ["set-option", "-t", "bmad-loop-x", "@bmad_project", value]


def test_set_session_option_passes_builtin_options_through(monkeypatch):
    # The gate is for `@` user options only. A builtin keeps the base path even
    # with a value the `@` branch would refuse — narrowing it here would change
    # a verb this backend has no evidence about.
    rec_ = _option_fake(monkeypatch)
    PsmuxMultiplexer().set_session_option("bmad-loop-x", "status-left", "-flag")
    assert rec_.argv[1:] == ["set-option", "-t", "bmad-loop-x", "status-left", "-flag"]


def test_set_session_option_refusal_free_failure_warns_not_raises(monkeypatch, capsys):
    # The free is best-effort like every other write in this channel: a dead
    # multiplexer must not abort session creation over a tag that is only an
    # optimization — but it must not pass silently either.
    _option_fake(monkeypatch, rc=1)
    PsmuxMultiplexer().set_session_option("bmad-loop-x", "@bmad_project", 'C:\\a"b')
    err = capsys.readouterr().err
    assert "transport" in err and "failed" in err


def test_set_session_option_write_failure_still_raises(monkeypatch):
    # An accepted value keeps the base's strict contract: session tagging runs
    # at session creation, where a dead multiplexer must not pass silently.
    _option_fake(monkeypatch, rc=1)
    with pytest.raises(TmuxError):
        PsmuxMultiplexer().set_session_option("bmad-loop-x", "@bmad_project", "C:\\app")


def test_list_windows_option_read_failure_degrades_to_unset_with_a_warning(monkeypatch, capsys):
    # A failed listing reads as "untagged", the same answer a genuinely untagged
    # window gives — safe because _ctl_window_candidates only claims an untagged
    # window whose run dir exists under THIS project, and run ids are unique. The
    # failure still warns: without it a prune --dry-run reports "nothing
    # prunable" with no trace of why. The other columns must survive intact.
    def fake(argv, **kwargs):
        if argv[1] == "show-options":
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, stdout="@1\tshell\t@1\n", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    rows = PsmuxMultiplexer().list_windows("ctl", ["window_id", "window_name", "@bmad_project"])
    assert rows == [("ctl:@1", "shell", "")]  # id column still qualified
    assert "listing failed" in capsys.readouterr().err


def test_list_windows_malformed_id_probe_degrades_to_unset(monkeypatch):
    # A probe value that is not a bare `@N` yields no key to look up, so the
    # column reads unset — same degrade as a dead listing.
    rec_ = _option_fake(monkeypatch, rows="weird\tshell\tweird\n", value="")
    rows = PsmuxMultiplexer().list_windows("ctl", ["window_id", "window_name", "@bmad_project"])
    assert rows[0][2] == ""
    assert rec_.calls  # the listing was still attempted


def test_list_windows_option_fill_declines_on_unroutable_session(monkeypatch):
    # The #221 degrade: `-t a:b` would route to server `a`. The id columns
    # degrade to bare ids; the option fill must decline the same way — "" with
    # no reads issued — rather than present another server's value as a tag.
    rec_ = _option_fake(monkeypatch, rows="@1\tshell\t@1\n")
    rows = PsmuxMultiplexer().list_windows("a:b", ["window_id", "window_name", "@bmad_project"])
    assert rows == [("@1", "shell", "")]
    assert len(rec_.calls) == 1  # the listing only — no show-options spawned


def test_parked_window_sweeps_orphan_keys(monkeypatch, tmp_path):
    # Enter-dismissing a parked window closes it without kill_window, so its
    # keys outlive it; launch reconciles. `__blw@7` has no window → freed.
    # `__blw@2` is live → kept. Foreign options are untouched — `@color_3`,
    # and even a hand-written `@theme_@3`, whose window `@3` is long gone: the
    # sweep matches the seam's own marker, not a naming convention.
    listing = (
        '@bmad_project__blw@7 "gone"\n'
        '@bmad_project__blw@2 "live"\n'
        '@color_3 "cfg"\n'
        '@theme_@3 "user"\n'
    )
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        out = {"new-window": "@2\n", "list-windows": "@1\n@2\n", "show-options": listing}.get(
            argv[1], ""
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    win = PsmuxMultiplexer().new_parked_window("ctl", "run-x", tmp_path, ["prog"], "@ret")
    assert win == "ctl:@2"
    unset = [c[5] for c in calls if c[1] == "set-option"]
    assert unset == ["@bmad_project__blw@7"]


def test_tmux_backend_forwards_option_columns_to_format(monkeypatch):
    # The tmux prune path depends on `#{@bmad_project}` reaching the -F format
    # string — real per-window options expand per row there. Only psmux
    # synthesizes the column.
    recorder = _RecordRun(stdout="@1\tshell\tproj\n")
    monkeypatch.setattr(tmux_base.subprocess, "run", recorder)
    rows = TmuxMultiplexer().list_windows("ctl", ["window_id", "window_name", "@bmad_project"])
    assert "#{@bmad_project}" in recorder.argv[-1]
    assert rows == [("@1", "shell", "proj")]


# `splitlines()` is the refusal, not a `\n` check: it also cuts on \v, \f, the
# file/group/record separators, NEL and the Unicode line/paragraph separators.
# Every one of them splits _scoped_options' line-by-line parse, so every one has
# to be refused \u2014 an `in "\r\n"` rewrite would look equivalent and quietly admit
# eight corrupting shapes.
@pytest.mark.parametrize(
    "sep",
    ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
    ids=lambda s: f"U+{ord(s):04X}",
)
def test_transportable_refuses_every_splitlines_separator(sep):
    assert not PsmuxMultiplexer._transportable(f"a{sep}b")


def test_sweep_snapshots_keys_before_live_windows(monkeypatch, tmp_path):
    # Order is the race guard: a window minted-and-tagged between the two
    # listings must have its key OUTSIDE the snapshot, so it can never read as
    # a false orphan. Pin the call order.
    order = []

    def fake(argv, **kwargs):
        order.append(argv[1])
        out = {"new-window": "@2\n", "list-windows": "@1\n@2\n", "show-options": ""}.get(
            argv[1], ""
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().new_parked_window("ctl", "run-x", tmp_path, ["prog"], "@ret")
    sweep = [v for v in order if v in ("show-options", "list-windows")]
    assert sweep == ["show-options", "list-windows"]


def test_sweep_unlistable_options_warns(monkeypatch, capsys):
    # show-options rc!=0 aborts the sweep: a sweep that silently fails every
    # launch leaks keys for the server's whole life with no signal anywhere.
    def fake(argv, **kwargs):
        rc = 1 if argv[1] == "show-options" else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer()._sweep_orphan_keys("ctl")
    assert "orphan-key sweep on ctl could not list options" in capsys.readouterr().err


def test_sweep_treats_empty_live_list_as_failed_probe(monkeypatch, tmp_path, capsys):
    # We just minted a window in this session, so an empty live listing is a
    # failed probe, not an empty session — believing it would sweep every key,
    # live windows included. It is also said out loud: since #525 list_window_ids
    # answers [] ONLY for a listing that proved the session gone, so reaching this
    # branch right after a mint means the server died under us — and silence would
    # leak keys with no signal.
    #
    # The stderr below is load-bearing, not decoration: it is psmux 3.3.8's real
    # vanished-session wording. Any other wording now RAISES (the sweep's outer
    # arm warns instead), which is a different branch than this test pins.
    listing = '@bmad_project__blw@2 "live"\n@bmad_project__blw@7 "gone"\n'
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "list-windows":
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="psmux: no server running on session 'ctl'"
            )
        out = {"new-window": "@2\n", "show-options": listing}.get(argv[1], "")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    PsmuxMultiplexer().new_parked_window("ctl", "run-x", tmp_path, ["prog"], "@ret")
    assert not [c for c in calls if c[1] == "set-option"]
    assert "orphan-key sweep on ctl could not list live windows" in capsys.readouterr().err


def test_sweep_transport_exception_never_fails_the_mint(monkeypatch, tmp_path, capsys):
    # The live-window probe can RAISE (the base converts a timeout to
    # TmuxError), not just answer empty — the sweep must swallow it (with a
    # trace) and the mint must still hand back the window id.
    def fake(argv, **kwargs):
        if argv[1] == "list-windows":
            raise subprocess.TimeoutExpired(argv, 1)
        out = {"new-window": "@2\n", "show-options": '@bmad_project__blw@7 "gone"\n'}.get(
            argv[1], ""
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    win = PsmuxMultiplexer().new_parked_window("ctl", "run-x", tmp_path, ["prog"], "@ret")
    assert win == "ctl:@2"
    assert "sweep failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [
        "a; b",
        "a;b",
        "C:\\Users\\O'Brien Files\\proj",
        "two  spaces",
        "C:/p",
        "\\\\srv\\share",
        "a ; b",
        "a \\; b",
        "C:\\dir with space\\",
        "\\\\srv\\share My Proj",
        "x\u00a0y",
        "-u",
    ],
)
def test_accepted_values_round_trip_through_the_listing_parse(monkeypatch, value):
    # The write gate and the read parser are two halves of one invariant:
    # every accepted value must read back IDENTICAL from the `@key "value"`
    # listing shape psmux emits — else the prune's equality compare breaks.
    # This is the bound on how far the gate may be narrowed: the wire getting
    # cleaner buys nothing for a shape this parse cannot carry.
    assert PsmuxMultiplexer._transportable(value)
    _option_fake(monkeypatch, value=f'@bmad_project__blw@3 "{value}"\n')
    options = PsmuxMultiplexer()._scoped_options("ctl")
    assert options == {"@bmad_project__blw@3": value}


def test_ctl_prune_scan_discriminates_projects_end_to_end(monkeypatch, tmp_path):
    # Acceptance-level: the real _ctl_window_candidates over the real psmux
    # backend (subprocess faked) — only this project's dead-run window is a
    # candidate; the other project's window and the shell window survive.
    from bmad_loop import runs
    from bmad_loop.tui import launch

    mine = str(tmp_path.resolve())
    listing = f'@bmad_project__blw@2 "{mine}"\n@bmad_project__blw@3 "C:/elsewhere"\n'

    def fake(argv, **kwargs):
        if argv[1] == "list-windows":
            out = "@1\tshell\t@1\n@2\trun-20260726-1\t@2\n@3\trun-20260726-2\t@3\n"
        elif argv[1] == "show-options":
            out = listing
        elif argv[1] == "has-session":
            out = ""
        elif argv[1] == "capture-pane":
            # the park banner, read through the qualified id the scan replays
            captured.append(argv[-1])
            out = "[bmad-loop exited 0 — press enter]\n\n"
        else:
            out = ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    captured: list[str] = []
    mux = PsmuxMultiplexer()
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(mux, "available", lambda: True)
    monkeypatch.setattr(mux, "current_window_id", lambda: None)  # outside any pane
    monkeypatch.setattr(launch, "get_multiplexer", lambda: mux)
    monkeypatch.setattr(launch, "mux_usable", lambda _mux: True)
    monkeypatch.setattr(runs, "is_run", lambda _dir: True)
    monkeypatch.setattr(runs, "engine_alive", lambda _dir: False)

    candidates, undetermined = launch._ctl_window_candidates(tmp_path)
    # The qualified candidate ids carry the control session's name.
    ctl = runs.ctl_session_for(tmp_path, mux)
    assert candidates == [(f"{ctl}:@2", "run-20260726-1")]
    assert captured == [f"{ctl}:@2"]
    assert undetermined == []


# ---------------------------------------- client verbs: observed effect (#317)


#: The one format the attached-count probe asks for. The session NAME rides
#: along with the count so the answer identifies which session it is about —
#: a `-t` read can be served by another server (gh-671).
ATTACHED_FMT = "#{session_attached}|#{session_name}"


def _client_fake(
    monkeypatch,
    *,
    attached,
    session="ctl",
    verb_rc=0,
    drains_on_switch=False,
    answered_session=None,
):
    """Script the two probes the client verbs measure with.

    ``attached`` is the successive COUNTS the probe answers, consumed in call
    order; the harness pairs each with the answering session name, exactly as
    ``ATTACHED_FMT`` makes psmux do. The delta verbs (``-l``, ``detach-client``)
    take two each — a detach that worked is ["1", "0"] and psmux's rc-0 no-op is
    ["1", "1"] — while ``switch-client -t`` takes ONE, the gate count read before
    it. Every verb exits ``verb_rc`` (0 by default), which only the ``-t`` leg
    reads.

    ``answered_session`` is the name the probe REPORTS, defaulting to the
    session we are in. Setting it apart from ``session`` is the misrouted read
    (gh-671): another server answering at rc 0 with a plausible count of its
    own.

    ``drains_on_switch`` makes the count answer ``"0"`` from the moment a
    ``switch-client`` has been seen, i.e. the session empties BECAUSE the verb
    ran — the one input that tells a gate read taken before the verb apart from
    one taken after it. Without it that ordering is unobservable here, since
    either position consumes the same single scripted answer.
    """
    monkeypatch.setenv("TMUX", "/tmp/psmux-1000/default,123,0")  # inside a pane
    monkeypatch.setenv("TMUX_PANE", "%9")  # the pane the probes pin to (gh-669)
    counts = list(attached)
    answered = session if answered_session is None else answered_session
    calls: list[list] = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[1] == "display-message" and argv[-1] == "#{session_name}":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{session}\n", stderr="")
        if argv[1] == "display-message" and argv[-1] == ATTACHED_FMT:
            drained = drains_on_switch and any(c[1] == "switch-client" for c in calls[:-1])
            answer = "0" if drained else counts.pop(0)
            return subprocess.CompletedProcess(argv, 0, stdout=f"{answer}|{answered}\n", stderr="")
        return subprocess.CompletedProcess(argv, verb_rc, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    return calls


def test_psmux_detach_reports_the_observed_drop(monkeypatch):
    calls = _client_fake(monkeypatch, attached=["1", "0"])
    assert PsmuxMultiplexer().detach_client() is True
    assert ["psmux", "detach-client"] in calls
    # both probes routed to the session, never left to the most-recent fallback
    assert calls.count(["psmux", "display-message", "-p", "-t", "ctl", ATTACHED_FMT]) == 2


def test_psmux_detach_with_nothing_attached_is_false(monkeypatch):
    """psmux's detach-client exits 0 with zero clients attached, so the exit
    code cannot answer this — the count has to. Reading rc here is exactly the
    vacuous True that strands the human (#317)."""
    calls = _client_fake(monkeypatch, attached=["0", "0"])
    assert PsmuxMultiplexer().detach_client() is False
    assert ["psmux", "detach-client"] in calls  # attempted, just not effective


def test_psmux_client_verbs_never_claim_an_unobservable_effect(monkeypatch):
    """A psmux build that does not carry #{session_attached} echoes something
    non-numeric; that degrades to False, never to a vacuous True."""
    _client_fake(monkeypatch, attached=["#{session_attached}", "#{session_attached}"])
    assert PsmuxMultiplexer().detach_client() is False


def test_psmux_detach_outside_a_pane_is_false(monkeypatch):
    """No TMUX, so current_session answers None: there is no session to measure
    and no client of ours to move. Answer False without issuing a flag-less
    detach, which psmux promotes server-side to detach-all."""
    # Scripted counts a probe COULD read, so removing the guard fails this on
    # its assertions rather than on the fixture running dry.
    calls = _client_fake(monkeypatch, attached=["1", "0"])
    monkeypatch.delenv("TMUX", raising=False)
    assert PsmuxMultiplexer().detach_client() is False
    assert not any(c[1] == "detach-client" for c in calls)


def test_psmux_switch_reports_a_same_session_move(monkeypatch):
    """The regression the delta could not see (#659): the target pane lives in
    THIS session, so the client moves between windows and the attached count
    never changes. rc plus "there was a client here" is what answers True — and
    the `-l` leg must stay unreached, since on a live client it drags that human
    out to whatever session psmux last had, and reports THAT as the success.

    `last_fallback=True` is what gives the last assertion teeth: with the
    default False the `-l` leg is unreachable by construction. The counts are
    scripted well past what either leg can consume for the same reason — put
    the verdict back on the delta and this must fail on its own assertions, not
    on a fixture running dry.
    """
    calls = _client_fake(monkeypatch, attached=["1"] * 6)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is True
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)


def test_psmux_switch_reports_a_cross_session_move(monkeypatch):
    """The move empties this session, and the gate still admits it: the count is
    read BEFORE the verb. `drains_on_switch` is what makes that ordering an
    observable input — take the read after the switch and the emptied session
    answers 0, refusing the very hand-back that just succeeded."""
    calls = _client_fake(monkeypatch, attached=["1"] * 4, drains_on_switch=True)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is True
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)
    # One gate read, routed at this session — the #315-safe shape the detach
    # tests pin for the delta legs, and the arity a re-added `after` read breaks.
    assert calls.count(["psmux", "display-message", "-p", "-t", "ctl", ATTACHED_FMT]) == 1


def test_psmux_switch_with_nothing_attached_cannot_vouch(monkeypatch):
    """psmux's switch-client exits 0 with no client to move, so rc alone would be
    the vacuous True the seam forbids; the gate count refuses it. The verb is
    still dispatched — the refusal is a verdict, not a skip — but the `-l`
    fallback must NOT be: it has no target form, so with nobody attached here it
    can only relocate a stranger's client.

    None, not False: False is the joint claim that the client is still in this
    window, and a session with nothing attached is the case that flatly refutes
    its second half. Answering False routes the caller to ATTENDED and leaves a
    --repeat sweep prompting a window nobody is viewing."""
    calls = _client_fake(monkeypatch, attached=["0"] * 4)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)


def test_psmux_switch_does_not_fall_back_after_a_switch_that_succeeded(monkeypatch):
    """The #659 drag, in the window the gate cannot vouch for: the count is
    unreadable (any transient probe failure, not just an old build) while the
    verb exits 0 and, on a supported build, really moved the client. Hanging the
    fallback on the verdict rather than the rc fires `-l` here — undoing a
    correct move and, worse, manufacturing the delta that reports it as success.

    And the verdict itself is None: on a supported build the client really did
    move, so the one thing this exit must not tell the caller is that a human is
    still sitting in front of this window."""
    calls = _client_fake(monkeypatch, attached=["#{session_attached}", "1", "0"])
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)


def test_psmux_switch_falls_back_then_reports_the_drop(monkeypatch):
    """A target that would not parse or no longer exists exits nonzero — the one
    direction psmux's exit code was always honest in — so the `-l` leg runs and
    answers on its own delta."""
    calls = _client_fake(monkeypatch, attached=["1", "1", "0"], verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is True
    assert ["psmux", "switch-client", "-l"] in calls


def test_psmux_switch_is_false_when_both_legs_fail(monkeypatch):
    calls = _client_fake(monkeypatch, attached=["1", "1", "1"], verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is False
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls
    assert ["psmux", "switch-client", "-l"] in calls


def test_psmux_switch_never_claims_an_unobservable_move(monkeypatch):
    """A build with no #{session_attached} to read cannot establish that a client
    was here, so rc 0 never becomes True — but the verb is dispatched anyway, so
    the degraded read costs the caller nothing but the claim.

    It costs it the opposite claim too, which is why this is None and not False.
    An unreadable count does not say WHICH world this is: on a pre-floor build
    `-t` is inert (psmux/psmux#483) and the client certainly stayed, while a
    transient probe failure on a supported build means it certainly moved — the
    case its sibling test pins. One branch, two physical stories, and nothing
    here can tell them apart. None is the only answer that does not pick one."""
    calls = _client_fake(monkeypatch, attached=["#{session_attached}"] * 3)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is None
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls


def test_psmux_switch_survives_a_transport_fault(monkeypatch):
    """A `-t` that cannot be spawned at all moved nobody — the documented False
    sentinel, never an escalation out of a seam whose callers treat the answer as
    advisory. The fault is scoped to `-t` on purpose: faulting both legs could
    not tell "the fallback ran and also faulted" from "it was never reached",
    and reaching it is the claim here — a fault is a failed switch, so the
    fallback is exactly as available as it is after a nonzero rc."""
    calls = _client_fake(monkeypatch, attached=["1", "1", "0"])
    probing = tmux_base.subprocess.run  # the fixture's scripted probes

    def boom(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-t"]:
            raise OSError("psmux vanished mid-call")
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is True
    assert ["psmux", "switch-client", "-l"] in calls


def test_psmux_switch_failed_rc_with_empty_session_still_dispatches_the_fallback(monkeypatch):
    """The one released `-l` with nobody attached here: a failed `-t` frees the
    fallback regardless of the gate, and `_client_left` then dispatches it and
    answers on its own delta. Pinned as the fallback leg's pre-#659 shape —
    skipping `-l` on an empty session would be a behavior change with its own
    review, not a side effect of the verdict split.

    0 -> 0 is no drop, but it is not the joint claim either: nobody was here to
    stay, so the leg answers None and the sweep stops prompting."""
    calls = _client_fake(monkeypatch, attached=["0", "0", "0"], verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert ["psmux", "switch-client", "-l"] in calls


def test_psmux_switch_timeout_does_not_fall_back(monkeypatch):
    """A timeout is the absence of an answer, not a failed switch: the server may
    have moved the client before the wait ran out. Treating it as proven failure
    fires `-l` at a client that already went where it was asked — the #659 drag,
    which then manufactures the delta that reports it as a success.

    None is the same refusal one level up: a False would tell the return path
    the client is still in this window, and the surviving return option is no
    rescue when the caller answers that by blocking on input() here."""
    calls = _client_fake(monkeypatch, attached=["1", "1", "0"])
    probing = tmux_base.subprocess.run

    def stall(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-t"]:
            raise subprocess.TimeoutExpired(argv, 30)
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", stall)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)


def test_psmux_switch_fallback_timeout_cannot_vouch(monkeypatch):
    """The `-t` leg is not the only one that can relocate a client without
    saying so. A `-l` whose answer never arrives may have moved the operator
    anyway, so the delta legs owe the same None — otherwise the walked-away
    client lands back in the ATTENDED bucket through the one path the #659 fix
    left measuring.

    The dispatch is recorded inside the stall, not read off `calls`: the raise
    pre-empts the fixture, and without the record "the fallback timed out" and
    "the fallback was never reached" would assert the same."""
    _client_fake(monkeypatch, attached=["1", "1", "1"], verb_rc=1)
    probing = tmux_base.subprocess.run
    dispatched: list[list[str]] = []

    def stall(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-l"]:
            dispatched.append(list(argv))
            raise subprocess.TimeoutExpired(argv, 30)
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", stall)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert dispatched == [["psmux", "switch-client", "-l"]]


def test_psmux_switch_fallback_with_an_unreadable_count_cannot_vouch(monkeypatch):
    """`-l` dispatched, its drop unmeasurable: the verb may have relocated the
    client, so the leg answers None rather than claiming one stayed. Only the
    fallback's own pair degrades — the `-t` gate read is scripted readable, so a
    blanket-unreadable fixture could not tell this from the rc-0 gate's None."""
    calls = _client_fake(
        monkeypatch, attached=["1", "#{session_attached}", "#{session_attached}"], verb_rc=1
    )
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert ["psmux", "switch-client", "-l"] in calls


def test_psmux_detach_timeout_still_answers_false(monkeypatch):
    """`_client_left` widened to a tri-state for the switch leg; the detach leg
    must not widen with it. Its caller already routes a failed detach to
    UNREACHABLE, so a None here would be a seam state with no consumer — and
    `detach_client` is typed bool."""
    _client_fake(monkeypatch, attached=["1", "0"])
    probing = tmux_base.subprocess.run

    def stall(argv, **kwargs):
        if argv[1] == "detach-client":
            raise subprocess.TimeoutExpired(argv, 30)
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", stall)
    assert PsmuxMultiplexer().detach_client() is False


def test_psmux_switch_transport_fault_without_fallback_is_false(monkeypatch):
    _client_fake(monkeypatch, attached=["1", "1", "1"])
    probing = tmux_base.subprocess.run

    def boom(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-t"]:
            raise OSError("psmux vanished mid-call")
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is False


def test_psmux_switch_outside_a_pane_is_false(monkeypatch):
    """No TMUX, so current_session answers None: no session to gate against and
    no client of ours to move. Answer False without issuing the switch."""
    calls = _client_fake(monkeypatch, attached=["1", "1"])
    monkeypatch.delenv("TMUX", raising=False)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is False
    assert not any(c[1] == "switch-client" for c in calls)


def test_psmux_switch_without_fallback_does_not_attempt_it(monkeypatch):
    # Scripted past the gate though the fallback is not expected: dropping the
    # `last_fallback` conjunct must fail this on its assertion, not on the
    # counts running dry.
    calls = _client_fake(monkeypatch, attached=["1", "1", "1"], verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is False
    assert not any(c[1:3] == ["switch-client", "-l"] for c in calls)


def test_psmux_switch_failed_rc_on_an_empty_session_cannot_vouch(monkeypatch):
    """The rc-nonzero twin of the gate above. Read what a nonzero rc means HERE
    before reading across from tmux: the live gate bounds psmux's exit code from
    both sides, and it does not divide the way tmux's does. A `-t` with nothing
    to move exits ZERO on this backend (test_premise_client_verbs_exit_zero_...)
    — psmux reports dispatch, not effect, which is the whole reason the count
    gate exists — and rc goes nonzero for a target that cannot RESOLVE
    (test_adopted_switch_client_rejects_an_unresolvable_target). So this state is
    a stale target over an empty session, not tmux's "no current client", which
    psmux never spends this code on.

    That makes it an edge rather than the return path's common shape, and the
    gate is still owed: the refusal proves no switch happened — the first half of
    the seam's False — while a measured 0 refutes the second half rather than
    supporting it, so the joint claim is not available and the answer is None.

    Scripted past the gate though no fallback is expected, so dropping the gate
    fails this on its assertion rather than on the counts running dry."""
    calls = _client_fake(monkeypatch, attached=["0", "0", "0"], verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is None
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls


def test_psmux_switch_failed_rc_with_an_unreadable_count_cannot_vouch(monkeypatch):
    """The gate's other half, pinned separately: a count that cannot be read at
    all. `verb_rc=1` is what separates this from the rc-0 arm's None — the two
    branches answer alike but are reached through opposite exit codes, so a
    fixture that left the rc at 0 would grade the wrong gate."""
    calls = _client_fake(monkeypatch, attached=["#{session_attached}"] * 3, verb_rc=1)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is None
    assert ["psmux", "switch-client", "-t", "ctl:%9"] in calls


def test_psmux_switch_transport_fault_on_an_empty_session_cannot_vouch(monkeypatch):
    """A spawn-level fault proves the verb never ran, which is why its sibling
    (a client measurably here) stays False. It says nothing about whether anyone
    is at this terminal, and that half is already in hand: the gate count is read
    BEFORE the verb, so this leaf can answer it on the fault exit too, where a
    probe taken afterwards would only be measuring the broken transport."""
    _client_fake(monkeypatch, attached=["0", "0", "0"])
    probing = tmux_base.subprocess.run

    def boom(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-t"]:
            raise OSError("psmux vanished mid-call")
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert PsmuxMultiplexer().switch_client("ctl:%9") is None


def test_psmux_switch_fallback_transport_fault_on_an_empty_session_cannot_vouch(monkeypatch):
    """The same rule one level down. `_client_left`'s fault exit answered False
    without consulting the count it had already taken, which its own docstring
    forbids — None when the session had nobody on it to begin with — and the
    fallback leg is the path that carried it back to the seam.

    The dispatch is recorded inside the fault, not read off `calls`: the raise
    pre-empts the fixture, so "the fallback faulted" and "the fallback was never
    reached" would otherwise assert the same."""
    _client_fake(monkeypatch, attached=["0", "0", "0"], verb_rc=1)
    probing = tmux_base.subprocess.run
    dispatched: list[list[str]] = []

    def boom(argv, **kwargs):
        if argv[1:3] == ["switch-client", "-l"]:
            dispatched.append(list(argv))
            raise OSError("psmux vanished mid-call")
        return probing(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert PsmuxMultiplexer().switch_client("ctl:%9", last_fallback=True) is None
    assert dispatched == [["psmux", "switch-client", "-l"]]


# ------------------------------- attached-count identity (gh-671)


def _count_fake(monkeypatch, *, rc=0, stdout=""):
    """Answer whatever the attached-count probe asks with one canned reply, and
    record every spawn — including the spawns that never happen, which is what
    the pre-flight refusals are asserted on."""
    calls: list[list] = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    return calls


def test_attached_count_reads_its_own_session(monkeypatch):
    calls = _count_fake(monkeypatch, stdout="2|ctl\n")
    assert PsmuxMultiplexer()._attached_clients("ctl") == 2
    assert calls == [["psmux", "display-message", "-p", "-t", "ctl", ATTACHED_FMT]]


def test_attached_count_refuses_a_differently_named_sessions_answer(monkeypatch):
    """A `-t` read resolves through the named port AND key files, so when that
    pair addresses another LIVE server the answer is that server's: rc 0, a
    plausible count, and a session nobody asked about. Measured on 3.3.8; both
    files are needed, since a key mismatch is rejected before the command runs.
    The name riding along with the count is the only thing that separates such
    an answer from our own."""
    _count_fake(monkeypatch, stdout="1|alive\n")
    assert PsmuxMultiplexer()._attached_clients("ctl") is None


def test_attached_count_refuses_an_unnamed_answer(monkeypatch):
    """An empty name field is an absent identity, not a matching one."""
    _count_fake(monkeypatch, stdout="2|\n")
    assert PsmuxMultiplexer()._attached_clients("ctl") is None


def test_attached_count_refuses_a_dead_server(monkeypatch):
    """Both a removed port file and a stale one whose process was killed answer
    `no server running on session` at rc 1 — measured, and the direction that
    was already safe. Pinned so the identity compare cannot mask a regression
    into rc 0 here.

    The stdout is a WELL-FORMED matching answer on purpose: with an empty one
    the parser refuses for its own reasons, so deleting the rc guard would leave
    this test green and pin nothing."""
    _count_fake(monkeypatch, rc=1, stdout="2|ctl\n")
    assert PsmuxMultiplexer()._attached_clients("ctl") is None


def test_attached_count_survives_a_separator_inside_the_session_name(monkeypatch):
    """The count is all digits and so cannot contain the separator: splitting
    once leaves the name whole, however many separators it carries."""
    _count_fake(monkeypatch, stdout="2|we|ird\n")
    assert PsmuxMultiplexer()._attached_clients("we|ird") == 2


def test_attached_count_refuses_a_colon_bearing_session_without_spawning(monkeypatch):
    """`a:b` parses as session `a`, window `b` (#221), so the read would address
    something else entirely — the rule current_return_target already applies."""
    calls = _count_fake(monkeypatch, stdout="2|foo\n")
    assert PsmuxMultiplexer()._attached_clients("foo:bar") is None
    assert calls == []


def test_attached_count_refuses_an_empty_session_without_spawning(monkeypatch):
    calls = _count_fake(monkeypatch, stdout="2|\n")
    assert PsmuxMultiplexer()._attached_clients("") is None
    assert calls == []


def test_switch_client_will_not_vouch_with_another_sessions_count(monkeypatch):
    """The gh-671 hazard at the verdict layer. Since #670 the gate count is read
    in the NONZERO direction, so a borrowed nonzero count would vouch for an
    rc-0 switch that moved nobody — a vacuous True that
    tui.launch.return_attached_client turns into RETURNED and a cleared return
    option. Unvouched must answer None, never True."""
    _client_fake(monkeypatch, attached=["1"], answered_session="alive")
    assert PsmuxMultiplexer().switch_client("ctl:%9") is None


def test_detach_verdict_refuses_a_borrowed_delta(monkeypatch):
    """The same substitution one layer down: a drop read off another session's
    counts is not our client leaving."""
    _client_fake(monkeypatch, attached=["1", "0"], answered_session="alive")
    assert PsmuxMultiplexer().detach_client() is False


def test_attached_count_refuses_a_name_differing_only_by_whitespace(monkeypatch):
    """`" ctl"` is not `"ctl"`: different registry entries, different servers.
    The requested name arrives pre-`.strip()`ped (`current_session` is
    `_display_message`), so this is the shape a whitespace-bearing session takes
    when some OTHER server answers for the normalized name — refuse it, exactly
    as any other differing name. The reverse direction needs no guard: a session
    really named `" ctl"` has no `ctl.port`, so the read fails closed at rc 1
    before any compare."""
    _count_fake(monkeypatch, stdout="1| ctl\n")
    assert PsmuxMultiplexer()._attached_clients("ctl") is None


# ------------------------------------------------- registry namespace (#537)


@pytest.mark.parametrize("bad", ["", "relative\\root", "."])
def test_run_refuses_a_registry_root_psmux_would_panic_on(monkeypatch, bad):
    """psmux asserts PSMUX_DATA_DIR absolute and non-empty and panics otherwise —
    a Rust panic and a nonzero exit, which `has_session` and friends read as an
    ordinary "no". A live session would read as gone for a reason nothing in the
    output names. Ablate the gate in `_run` and this passes the value straight
    through to the spawn, which is the whole defect."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", bad)

    with pytest.raises(TmuxError) as exc:
        PsmuxMultiplexer()._run(["has-session", "-t", "s"], check=False)
    assert "PSMUX_DATA_DIR" in str(exc.value)
    assert run.calls == []  # refused before the spawn, not after


def test_run_refuses_a_bad_root_carried_by_an_explicit_per_call_env(monkeypatch):
    """`new_session` builds its own env, so the gate reads the EFFECTIVE
    environment rather than only the inherited one."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.delenv("PSMUX_DATA_DIR", raising=False)

    with pytest.raises(TmuxError):
        PsmuxMultiplexer()._run(["has-session"], check=False, env={"PSMUX_DATA_DIR": "rel"})
    assert run.calls == []


def test_run_passes_an_absolute_root_through_untouched(monkeypatch, tmp_path):
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))

    PsmuxMultiplexer()._run(["has-session", "-t", "s"], check=False)
    # env=None: the child inherits this process's environment, which is how the
    # one export reaches every verb.
    assert run.kwargs["env"] is None


def test_run_never_shadows_an_explicit_per_call_env(monkeypatch, tmp_path):
    """The seam's process-wide export must not overwrite what a caller passed —
    the live suite's isolated fixture root is exactly such a caller."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path / "process"))
    theirs = {"PSMUX_DATA_DIR": str(tmp_path / "theirs")}

    PsmuxMultiplexer()._run(["has-session"], check=False, env=theirs)
    assert run.kwargs["env"] == theirs


def test_default_registry_instance_spawns_with_the_variable_removed(monkeypatch, tmp_path):
    """Unbinding is done by REMOVING the variable, so psmux computes its own
    default root — never by respelling `%USERPROFILE%\\.psmux` in Python."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))

    PsmuxMultiplexer(default_registry=True)._run(["list-sessions"], check=False)
    env = run.kwargs["env"]
    assert "PSMUX_DATA_DIR" not in env
    # A copy of the parent env, not a fresh one: a Windows child needs SystemRoot.
    assert set(env) == set(os.environ) - {"PSMUX_DATA_DIR"}


def test_default_registry_instance_keeps_an_explicit_envs_other_scrubbing(monkeypatch, tmp_path):
    """`new_session`'s claude-var scrub is the env this composes onto; unbinding
    the registry must not undo it."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    scrubbed = {"PSMUX_ALLOW_NESTING": "1", "PSMUX_DATA_DIR": str(tmp_path)}

    PsmuxMultiplexer(default_registry=True)._run(["kill-session"], check=False, env=scrubbed)
    assert run.kwargs["env"] == {"PSMUX_ALLOW_NESTING": "1"}


def test_session_name_key_is_the_transports_answer():
    """ "Are these the same session name?" belongs to the transport, never to
    a constant in core: tmux compares exactly (measured on 3.4 —
    `bmad-loop-ctl` and `bmad-loop-CTL` coexist), while psmux resolves names
    through NTFS port files, which fold case (measured on 3.3.8 — the
    uppercase target addresses, duplicates against, and kills the lowercase
    session). A constant fold destroyed a tmux run dir under a live
    case-variant agent; a constant exact-compare would blind psmux's
    control-session discount.

    Ablate the psmux override and its half fails; fold the base default and
    the tmux half fails."""
    assert TmuxMultiplexer().session_name_key("bmad-loop-CTL") == "bmad-loop-CTL"
    assert PsmuxMultiplexer().session_name_key("bmad-loop-CTL") == "bmad-loop-ctl"


def test_registry_root_reports_the_root_in_force(monkeypatch, tmp_path):
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    assert PsmuxMultiplexer().registry_root() == str(tmp_path)


def test_registry_root_is_none_on_the_default_registry(monkeypatch, tmp_path):
    """Nothing an operator would have to export to reach it — the same None a
    namespace-less backend answers, and correctly so for the one caller."""
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    assert PsmuxMultiplexer(default_registry=True).registry_root() is None
    monkeypatch.delenv("PSMUX_DATA_DIR")
    assert PsmuxMultiplexer().registry_root() is None


def test_tmux_has_no_registry_namespace(monkeypatch, tmp_path):
    """tmux addresses a server by socket; there is no root to disclose, and the
    variable being set for a psmux next door must not make one appear."""
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    assert TmuxMultiplexer().registry_root() is None
    assert TmuxMultiplexer().legacy_registries() == []


def test_legacy_registries_offers_psmuxs_default_root(monkeypatch, tmp_path):
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    legacy = PsmuxMultiplexer().legacy_registries()
    assert len(legacy) == 1
    assert legacy[0]._default_registry is True


def test_legacy_registries_is_empty_when_this_process_is_already_on_the_default(monkeypatch):
    """The primary pass already covers that registry; a second one would double
    every kill's report."""
    monkeypatch.delenv("PSMUX_DATA_DIR", raising=False)
    assert PsmuxMultiplexer().legacy_registries() == []


def test_legacy_registries_also_sweeps_the_displaced_ambient_root(monkeypatch, tmp_path):
    """A machine whose operator exported an absolute `PSMUX_DATA_DIR` before the
    upgrade kept its bmad-loop sessions in THAT registry — the old backend simply
    inherited the variable. This branch overrides it, so returning only psmux's
    default assumes a pre-upgrade world that machine never had: `stop`, `attach`
    and `cleanup` would each see nothing while the coding processes ran on, and
    cleanup would report a clean sweep.

    Ablate the displaced arm of `legacy_registries` and only the default-registry
    instance comes back."""
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", str(tmp_path / "theirs"))
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path / "ours"))

    legacy = PsmuxMultiplexer().legacy_registries()
    assert [x.registry_root() for x in legacy] == [None, str(tmp_path / "theirs")]
    assert legacy[0]._default_registry is True


def test_a_bound_instance_spawns_under_its_own_root(monkeypatch, tmp_path):
    """The binding is per instance and lands in the CHILD's env, never in this
    process's: the sweep runs on a TUI worker thread beside other threads issuing
    ordinary verbs, and a global swap would aim one of those at the wrong
    registry for as long as it was in place.

    Ablate the `registry_root` arm of `_run` and the child inherits this
    process's root instead — the sweep would then re-scan its own registry and
    report the displaced one as empty."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path / "ours"))

    PsmuxMultiplexer(registry_root=str(tmp_path / "theirs"))._run(["list-sessions"], check=False)
    assert run.kwargs["env"]["PSMUX_DATA_DIR"] == str(tmp_path / "theirs")
    assert os.environ["PSMUX_DATA_DIR"] == str(tmp_path / "ours")  # untouched


def test_a_bound_instance_still_refuses_a_root_psmux_would_panic_on(monkeypatch, tmp_path):
    """The absoluteness gate covers the bound arm too — a relative bound root
    would panic psmux exactly as an inherited one does, and the nonzero exit
    reads to every observer as an ordinary "no sessions"."""
    run = _RecordRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))

    with pytest.raises(TmuxError) as exc:
        PsmuxMultiplexer(registry_root="relative\\root")._run(["list-sessions"], check=False)
    assert "PSMUX_DATA_DIR" in str(exc.value)
    assert run.calls == []


def test_legacy_registries_skips_a_displaced_root_that_is_the_one_in_force(monkeypatch, tmp_path):
    """Nothing moved, so there is nothing extra to sweep — the primary pass is
    already addressing it. psmux's default is still offered, as always: this
    process is pointed away from it either way."""
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", str(tmp_path))
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    assert [x._default_registry for x in PsmuxMultiplexer().legacy_registries()] == [True]


@pytest.mark.parametrize("bad", ["", "relative\\root"])
def test_legacy_registries_skips_a_displaced_root_psmux_would_panic_on(monkeypatch, tmp_path, bad):
    """Same rule as the primary root: a sweep that appeared to work while the
    registry was unreachable would read as "nothing to clean"."""
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", bad)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    assert [x._default_registry for x in PsmuxMultiplexer().legacy_registries()] == [True]


def test_note_displaced_registry_keeps_the_first_value(monkeypatch):
    """The operator's own root is what the FIRST call carries — `_configure_mux`
    runs once per process, ahead of dispatch. A later call would be handing back
    a root this process itself exported, which is not a pre-upgrade world."""
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", None)
    psmux_backend.note_displaced_registry("")  # empty is nothing displaced
    assert psmux_backend._DISPLACED_ROOT is None
    psmux_backend.note_displaced_registry("C:\\theirs")
    psmux_backend.note_displaced_registry("C:\\ours")
    assert psmux_backend._DISPLACED_ROOT == "C:\\theirs"


@pytest.mark.parametrize("bad", ["", "relative\\root"])
def test_legacy_registries_is_empty_under_a_root_psmux_would_panic_on(monkeypatch, bad):
    """The primary pass is not running either, and a sweep that appeared to work
    while the real registry was unreachable would read as "nothing to clean"."""
    monkeypatch.setenv("PSMUX_DATA_DIR", bad)
    assert PsmuxMultiplexer().legacy_registries() == []


def test_pane_target_uses_the_pane_read_at_create(rec, tmp_path):
    """#948: new_window reads the launched pane in the same create, so
    pane_target needs no later listing that a split or swap could have
    reordered. Ablation: drop the stash lookup and this lists panes."""
    mux = PsmuxMultiplexer()
    rec.stdout = "@2 %2\n"
    assert mux.new_window("s", "n", tmp_path, {}, "cmd") == "s:@2"
    rec.stdout = "0 %9\n"
    assert mux.pane_target("s:@2") == "s:@2.%2"
    assert rec.argv[1] == "new-window"


def test_a_create_without_a_pane_id_drops_a_stale_one(rec, tmp_path):
    """A restarted server can reuse a window id; when that create reports no
    pane id, pane_target lists panes instead of trusting the old window's.
    Ablation: keep the stale entry and this answers the old %2."""
    mux = PsmuxMultiplexer()
    rec.stdout = "@2 %2\n"
    mux.new_window("s", "n", tmp_path, {}, "cmd")
    rec.stdout = "@2\n"
    mux.new_window("s", "n", tmp_path, {}, "cmd")
    rec.stdout = "0 %9\n"
    assert mux.pane_target("s:@2") == "s:@2.%9"


def test_pane_target_keeps_the_session_qualified_window(rec):
    """#948 on psmux: `session:@N.%M` — the session routes the client to the right
    per-session server, the `%M` slot names the launched pane by id."""
    rec.stdout = "0 %2\n1 %3\n"
    assert PsmuxMultiplexer().pane_target("s:@2") == "s:@2.%2"
    assert rec.argv[-5:] == ["list-panes", "-t", "s:@2", "-F", "#{pane_index} #{pane_id}"]


def test_send_text_refuses_while_a_mode_is_open(rec):
    """#949 on psmux: a mode takes the text as mode keys and passes only Enter, so
    nothing is typed while `#{pane_in_mode}` is set (server-wide on psmux 3.4.0,
    psmux/psmux#828)."""
    rec.stdout = "1\n"
    with pytest.raises(MultiplexerError, match="pane mode"):
        PsmuxMultiplexer().send_text("s:@2.%2", "go on")
    assert [argv for argv, _ in rec.calls if "send-keys" in argv] == []


def test_send_keys_presses_each_named_key_without_l(rec):
    """#855 on psmux (inherited): the mode probe, then one `send-keys` per named
    key with no `-l` and no Enter appended."""
    rec.stdout = "0\n"
    PsmuxMultiplexer().send_keys("s:@2.%2", "Escape")
    sends = [argv for argv, _ in rec.calls if "send-keys" in argv]
    assert len(sends) == 1
    assert sends[0][-4:] == ["send-keys", "-t", "s:@2.%2", "Escape"]
    assert "-l" not in sends[0]


def test_send_keys_refuses_while_a_mode_is_open(rec):
    rec.stdout = "1\n"
    with pytest.raises(MultiplexerError, match="pane mode"):
        PsmuxMultiplexer().send_keys("s:@2.%2", "Enter")
    assert [argv for argv, _ in rec.calls if "send-keys" in argv] == []
