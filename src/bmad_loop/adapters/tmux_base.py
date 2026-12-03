"""Shared tmux-family backend base for the terminal-multiplexer seam.

This module is the **quarantine** for tmux/POSIX-shell knowledge: every tmux
invocation and POSIX-shell trailer lives here (and in its POSIX leaf
:mod:`.tmux_backend`). The point of the split is that a tmux-*family* backend —
the native-Windows :mod:`.psmux_backend` leaf — can subclass :class:`BaseTmuxBackend` and
swap only class attributes (:attr:`BaseTmuxBackend._BINARY` for the spawned
binary, :attr:`BaseTmuxBackend._ENCODING` / :attr:`BaseTmuxBackend._ERRORS`
for output decoding, :attr:`BaseTmuxBackend._SESSION_GONE_STDERR` for the stderr
wordings that prove a session is gone rather than a listing merely failed, #525
— a scrubbed
per-call ``env`` is a ``_run`` parameter, and an :meth:`BaseTmuxBackend._run`
override is left for timeout tweaks) plus the shell-dialect hooks (``_shell_wrap``, ``_join_argv``,
``_parked_trailer``, ``_source_prefix``, ``_window_launch`` and the
``_EXIT_CAPTURE``/``_ECHO``/``_PARK`` fragments), **without editing**
:mod:`.tmux_backend`. For :meth:`~BaseTmuxBackend.new_window` /
:meth:`~BaseTmuxBackend.new_parked_window` the hooks replace method-body
overrides entirely; :meth:`~BaseTmuxBackend.pipe_pane` still hands the
multiplexer a POSIX ``cat >>`` redirection, so a non-POSIX leaf overrides it
directly, alongside whatever divergences its multiplexer forces on it. The
POSIX launch-pid prelude (DW-507, :data:`LAUNCH_PRELUDE`) is added by the POSIX
leaf's ``_window_launch``, not this base's, so a leaf that swaps ``_shell_wrap``
for another dialect never inherits POSIX source.

Every method that talks to tmux funnels through :meth:`BaseTmuxBackend._run`, the
one place a subprocess is spawned. See :mod:`.multiplexer` for the contract.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .multiplexer import (
    ALLOWED_KEYS,
    PARKED_BANNER,
    UNSET,
    MultiplexerError,
    TerminalMultiplexer,
    Unset,
    fold_version,
)

TMUX_TIMEOUT_S = 30
# Per-window option value (vs a pane target) telling the parked trailer to detach
# the client rather than switch it. Recorded targets are backend-composed pane
# targets (bare %N on tmux, =session:%N on psmux — see
# TerminalMultiplexer.current_return_target), so this never collides with one.
PARKED_RETURN_DETACH = "detach"
#: Names the launched CLI's pid inside a coding-CLI window (DW-507). The relays
#: walk their own parent chain against it to tag each hook event's lineage, so a
#: nested CLI's hooks can be told from the launched one's. A session-protocol
#: variable read only by the stdlib relays, so it is not in ``envvars``.
LAUNCH_PID_ENV = "BMAD_LOOP_LAUNCH_PID"
#: The POSIX ``sh -c`` source that records the launched pid and then runs the
#: window's command (``$1``) under the pane's ``$SHELL`` — tmux's
#: ``default-shell`` — exactly as a bare ``new-window <command>`` would
#: (DW-507; see ``TmuxMultiplexer._window_launch``).
LAUNCH_PRELUDE = f'{LAUNCH_PID_ENV}=$$; export {LAUNCH_PID_ENV}; exec "${{SHELL:-/bin/sh}}" -c "$1"'


class TmuxError(MultiplexerError):
    pass


class BaseTmuxBackend(TerminalMultiplexer):
    """tmux-family backend: all argv construction and every contract method, with
    one overridable subprocess primitive (:meth:`_run`) every call funnels through.
    The seam-canonical target grammar (``=session[:window]``, see
    :meth:`TerminalMultiplexer.target`) coincides with tmux's exact-match target
    syntax, so targets pass straight through to tmux — never parsed here."""

    #: The binary every spawn, PATH probe, and in-source client verb targets.
    #: A tmux-family leaf whose binary is not literally named ``tmux`` overrides
    #: this one name instead of any method body.
    _BINARY = "tmux"
    #: Global flags placed between :attr:`_BINARY` and every verb :meth:`_run`
    #: spawns. Empty here; the tmux leaf forces UTF-8 output with them (#881).
    _CLIENT_FLAGS: tuple[str, ...] = ()
    #: Output decoding for captured tmux text. ``None`` = locale default,
    #: byte-identical to a bare ``text=True``; a leaf whose binary always emits
    #: UTF-8 (psmux, and tmux under ``-u``) sets ``"utf-8"``.
    _ENCODING: str | None = None
    #: Decode error handling to pair with :attr:`_ENCODING`. ``"backslashreplace"``
    #: on every platform (#380): a stray byte the codec cannot decode degrades
    #: visibly to a ``\xNN`` escape in the captured text instead of raising
    #: mid-capture. Honored even where :attr:`_ENCODING` is None, so POSIX keeps
    #: the locale codec and only stops being strict. A leaf may still override.
    _ERRORS: str | None = "backslashreplace"
    #: stderr fragments (matched case-insensitively, as substrings) that PROVE
    #: the target session is gone, as opposed to a listing that merely failed.
    #: This is the whole discrimination rule behind :meth:`_session_proved_gone`
    #: — see it for why the answer has to be stderr and why the tuple is narrow.
    #: A tmux-family leaf whose multiplexer words this differently overrides the
    #: tuple; psmux deliberately does not (its own wordings are covered — see
    #: the note in :mod:`.psmux_backend`).
    _SESSION_GONE_STDERR: tuple[str, ...] = ("no server running", "can't find session")
    #: The window-scoped sibling of :attr:`_SESSION_GONE_STDERR`, read by
    #: :meth:`_window_proved_gone` on top of it (a gone session or server takes
    #: its windows with it). Same allowlist rule, same matching. Measured on
    #: tmux 3.7c (``list-panes -t @999`` → rc 1, ``can't find window: @999``);
    #: psmux words it the same for tmux parity (``psmux: can't find window:
    #: @N``, the #545 client-side validator, source-read at v3.3.8).
    _WINDOW_GONE_STDERR: tuple[str, ...] = ("can't find window",)
    #: Whether an exit-0 listing with no rows is a real answer ("this session
    #: has no windows") in :meth:`_list_session_rows`. True for tmux, whose
    #: client exits non-zero whenever it cannot read the server. A leaf whose
    #: client can print nothing and exit 0 for a live session sets it False, so
    #: that silence raises instead of reading as a death (#525's contract).
    _EMPTY_LISTING_IS_AN_ANSWER = True
    #: Prefixes of a ``list-sessions`` row that cannot be a session name, on
    #: top of the empty row :meth:`_is_session_row` always refuses: the
    #: client's own words printed where a server's answer belongs (#919). A
    #: leaf whose client prints such rows at exit 0 declares them; tmux prints
    #: none, so the tuple is empty here.
    _NON_SESSION_ROW_PREFIXES: tuple[str, ...] = ()
    #: Prefix of the stderr line a leaf's ``list-sessions`` prints for each
    #: server it could not read, when it then exits non-zero after printing
    #: the rows that did answer (see :meth:`_is_partial_listing`). tmux has one
    #: server, so its listing is never partial and the prefix is empty here.
    _PARTIAL_LISTING_STDERR_PREFIX = ""
    #: ``-n`` name of every session's window 0, so no window bmad-loop creates is
    #: left for the multiplexer to name (psmux auto-renames unnamed windows to
    #: their foreground process). One literal for both ``new_session`` argvs.
    #: It must never be run-shaped (``run-``/``sweep-``/``resume-``/``resolve-``,
    #: ``tui.launch._CTL_WINDOW_RE``), or window 0 of the shared ctl session
    #: would list as a run window.
    _INITIAL_WINDOW_NAME = "shell"
    #: Diagnostic from the last :meth:`version` probe (see
    #: :meth:`TerminalMultiplexer.version_error`). A class-level default so an
    #: instance that never probed answers None instead of AttributeError.
    #: Per-instance and unsynchronized: only a caller that OWNS the instance may
    #: read it back (``detect_multiplexers`` builds one per row). The
    #: ``get_multiplexer()`` singleton is shared across the TUI's worker threads,
    #: and ``mux_usable`` probes ``version()`` on it — a reader there can be
    #: handed another thread's failure.
    _version_error: str | None = None

    def _run(
        self,
        argv: list[str],
        *,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """The ONE place tmux is spawned. ``argv`` are the args after the binary.

        With ``check=True`` a non-zero exit raises :class:`TmuxError` (the strict
        form behind ``_tmux``); with ``check=False`` the completed process is
        returned as-is so callers can apply their own tolerant return-code handling.
        A timeout / missing binary always propagates (``TimeoutExpired`` / ``OSError``)
        so callers' existing ``try/except`` still fires.

        ``env`` (keyword-only, default ``None`` → inherit the parent env) lets one
        caller spawn with a scrubbed env without mutating this process's; decoding is
        the :attr:`_ENCODING` class attr. A leaf sets those rather than overriding here.
        Build a scrubbed env by copying the parent env and *removing* the offending
        vars — not from scratch (on Windows the child needs ``SystemRoot`` etc.).
        """
        proc = subprocess.run(
            [self._BINARY, *self._CLIENT_FLAGS, *argv],
            capture_output=True,
            text=True,
            encoding=self._ENCODING,
            errors=self._ERRORS,
            env=env,
            timeout=TMUX_TIMEOUT_S,
        )
        if check and proc.returncode != 0:
            raise TmuxError(f"{self._BINARY} {' '.join(argv[:2])} failed: {proc.stderr.strip()}")
        return proc

    def _show_environment(
        self,
        scopes: list[list[str]],
        name: str,
        on_fault: Callable[[str], None] | None,
        *,
        fold_case: bool = False,
    ) -> str | Unset | None:
        """The ``inherited_env`` parse (#731), shared by the leaves that answer
        it: ``show-environment <scope> NAME`` is asked of each scope in order,
        and the first answer wins. Private, so a tmux-family leaf keeps the
        seam's Unknown default until it names the scopes its binary answers.

        Replies, measured on tmux 3.4 and psmux 3.4.0: ``NAME=value`` is the
        value (``NAME=`` is a set-empty ``""``), ``-NAME`` is the removal marker
        (known-unset), and rc 1 with exactly ``unknown variable: NAME`` is a miss
        in that scope, so the next one is asked; a miss in every scope is
        known-unset. Anything else — another error such as ``no such session``,
        a timeout, a missing binary, an unparseable reply — is a fault:
        ``None``, reported once through ``on_fault``. ``fold_case`` matches the
        echoed name case-insensitively, for a binary that answers with the
        spelling it stores (psmux on Windows: ``PATH`` comes back ``Path=``)."""

        def same(echoed: str) -> bool:
            return echoed.casefold() == name.casefold() if fold_case else echoed == name

        for scope in scopes:
            argv = ["show-environment", *scope, name]
            try:
                proc = self._run(argv, check=False)
            except (subprocess.SubprocessError, OSError, UnicodeError, TmuxError) as exc:
                return self._env_fault(argv, str(exc), on_fault)
            reply = proc.stdout.removesuffix("\n")
            if proc.returncode == 0:
                if "\n" not in reply:
                    if reply.startswith("-") and same(reply[1:]):
                        return UNSET
                    echoed, eq, value = reply.partition("=")
                    if eq and same(echoed):
                        return value
                return self._env_fault(argv, f"unexpected reply {reply!r}", on_fault)
            # A miss is exactly the binary's own line for exactly this name;
            # anything merely containing the words (a socket path, say) is a fault.
            if proc.returncode != 1 or proc.stderr.strip() != f"unknown variable: {name}":
                detail = proc.stderr.strip() or f"exit {proc.returncode}"
                return self._env_fault(argv, detail, on_fault)
        return UNSET

    def _env_fault(
        self, argv: list[str], detail: str, on_fault: Callable[[str], None] | None
    ) -> None:
        if on_fault is not None:
            on_fault(f"{self._BINARY} {' '.join(argv)} failed: {detail}")

    def _session_proved_gone(self, proc: subprocess.CompletedProcess[str]) -> bool:
        """Whether a non-zero listing exit PROVES the session no longer exists.

        The discrimination the seam's ``[]`` rests on (#525). A non-zero exit
        covers two unrelated answers: the session is gone (an ordinary,
        knowable fact) and the listing could not be taken at all (a server that
        errored while its windows are alive, a rejected auth, an unreachable
        port). Folding both to ``[]`` reports the second as "this session has
        no windows" — a death the engine acts on and a kill the prune reports
        as verified.

        Only stderr can tell them apart: the exit CODE cannot (both multiplexers
        exit 1 for everything), and a confirming ``has_session`` round trip
        cannot either — that predicate folds every non-zero exit to False by its
        own documented contract, so it answers "gone" for exactly the auth and
        timeout faults this discrimination exists to catch.

        The tuple is an ALLOWLIST, deliberately: an unrecognized wording is
        unknowable, never proof. The failure mode of a too-narrow tuple (a
        vanished session read as unverifiable) is loud and self-clearing; a
        too-wide one silently restores the bug. Measured rather than assumed,
        on tmux 3.4 and psmux 3.3.8 — see the ``_SESSION_GONE_STDERR`` rows in
        tests/test_multiplexer.py, which carry the transcript. Neither binary
        localizes these strings, so a case-insensitive substring match is enough.

        Both operands are folded, not just the captured text: the case-folding is
        a promise to the OVERRIDING leaf, and folding one side only would honor it
        for the base's own (already lower-case) tuple while silently breaking a
        leaf that spelled its fragment the way its binary prints it. A BLANK
        fragment is dropped rather than matched: ``"" in err`` is true for every
        error there is, and ``" " in err`` for very nearly as many — any message
        with a space in it. Either is #525 restored in full and in silence, from
        an authoring slip (a trailing comma, a fragment built from config) that
        no reviewer would see, so the two slips that could reintroduce the bug
        cannot. The fragment is dropped, not stripped: a leaf that meant a
        leading space meant it, and silently re-anchoring its fragment would
        substitute a different rule for the one it declared.
        """
        return self._stderr_names(proc, self._SESSION_GONE_STDERR)

    def _window_proved_gone(self, proc: subprocess.CompletedProcess[str]) -> bool:
        """Whether a non-zero exit of a WINDOW-targeted read proves that window
        no longer exists: its session is proved gone, or the multiplexer said
        it cannot find the window (:attr:`_WINDOW_GONE_STDERR`). The same
        allowlist discipline as :meth:`_session_proved_gone`."""
        return self._session_proved_gone(proc) or self._stderr_names(proc, self._WINDOW_GONE_STDERR)

    @staticmethod
    def _stderr_names(proc: subprocess.CompletedProcess[str], fragments: tuple[str, ...]) -> bool:
        # The matching rule behind both proved-gone predicates — case-folded on
        # both operands, blank fragments dropped; see _session_proved_gone.
        err = proc.stderr.lower()
        return any(f.lower() in err for f in fragments if f.strip())

    def _warn_unproven_listing(
        self,
        verb: str,
        proc: subprocess.CompletedProcess[str] | BaseException | list[str],
        on_fault: Callable[[str], None] | None = None,
    ) -> None:
        """Say out loud that a METADATA listing failed for a reason other than the
        session being gone (#525).

        The same lens as :meth:`list_window_ids`, the opposite conclusion: these
        callers read tags and window rows, not liveness, and their sentinel
        degrades toward doing NOTHING — an empty candidate list prunes nothing,
        an unread tag reads as untagged and is left alone — so the documented
        ``[]`` / ``{}`` stays. What was missing is the signal: a server erroring
        on every call made the tool behave as if the sessions it manages had
        simply stopped existing, with nothing on stderr to say why. Silent for a
        genuinely gone session, which is an answer, not a fault.

        Takes the completed process OR the transport exception that replaced one:
        a timeout and a spawn that died prove no more about the session than an
        unrecognized non-zero exit does, and the caller's sentinel is the same,
        so the signal must be too. Or takes the rows a listing that exited 0
        printed where session names belong (see :meth:`_is_session_row`): each
        stands for a session the listing could not read, so it is the same
        fault, reported while the names that did answer are kept (#919).

        The one failure left deliberately silent is a multiplexer that is not
        installed at all: a box without one has no sessions to report on, so the
        absence is an answer rather than a fault (the standing reading, see
        :meth:`list_sessions`). That check lives HERE, gating only the
        diagnostic, and must not be hoisted into the callers as an early return.
        A ``shutil.which`` short-circuit ahead of :meth:`_run` decides the
        RETURN VALUE from the ambient PATH, which makes the seam unreachable
        through the one spawn primitive — every caller and every test that
        injects a transport gets the sentinel no matter what it injected, and
        the divergence hides on whichever platform happens to have the binary.
        Gating the warning costs one failed exec on a binary-less box and keeps
        the answer where the contract says it comes from.

        Warn-only by construction, like every other diagnostic in this module:
        under the TUI stderr is captured for the app's whole run (see
        ``tui/app.py``), so this is a CLI-visible signal. A caller that owns a
        channel the operator does see passes ``on_fault`` (see
        :meth:`list_sessions_reporting`): the fault goes there, without the
        ``warning:`` prefix and the "reading it as empty" consequence — the
        caller words its own — and is not also printed. The same gates decide
        whether anything is said at all.
        """
        if not shutil.which(self._BINARY):
            return
        consequence = "reading it as empty"
        if isinstance(proc, BaseException):
            outcome, detail = "failed", f"{type(proc).__name__}: {proc}"
        elif isinstance(proc, list):
            outcome = "printed a row that cannot be a session name"
            detail = ", ".join(repr(row) for row in proc)
            # The names that did answer are kept (#919), so the listing is not
            # read as empty: only the sessions behind these rows are unknown.
            consequence = "keeping the names that answered"
        elif self._is_partial_listing(proc):
            # Every stderr line names a server that did not answer; the rows
            # of the ones that did are kept, as for the exit-0 rows above.
            outcome = f"exited {proc.returncode}"
            detail = proc.stderr.strip()
            consequence = "keeping the names that answered"
        else:
            if self._session_proved_gone(proc):
                return
            outcome = f"exited {proc.returncode}"
            detail = proc.stderr.strip() or "(no stderr)"
        if on_fault is not None:
            on_fault(f"{self._BINARY} {verb} {outcome} without proving the session gone: {detail}")
            return
        print(
            f"warning: {self._BINARY} {verb} {outcome} without proving "
            f"the session gone; {consequence}: {detail}",
            file=sys.stderr,
        )

    def _tmux(self, *args: str) -> str:
        # The strict form: a non-zero exit already raises TmuxError inside _run.
        # A timeout / missing binary escapes _run raw, so trap it here once and
        # re-raise as the seam type — this covers every _tmux caller (new_session,
        # set_session_option, new_window, new_parked_window, send_text) and, via
        # its own `except TmuxError`, pipe_pane too.
        try:
            return self._run(list(args), check=True).stdout.strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise TmuxError(f"{self._BINARY} {args[0] if args else ''} failed: {exc}") from exc

    # ----------------------------------------------------------- sessions

    def has_session(self, name: str) -> bool:
        # has-session returns nonzero for an absent session (a normal answer, not an
        # error), so this can't use check=True. But a timeout or a missing binary
        # is a real backend failure: raise the seam type so callers catch it via
        # MultiplexerError instead of a raw subprocess error escaping.
        #
        # Strength of a False: EVERY nonzero exit maps to it — "no such session",
        # "no server running", and a target the grammar could not parse alike. That
        # is exactly right for the create-if-missing callers this predicate was
        # written for, where a wrong False self-corrects on the next line. It is
        # weaker than it looks for a caller that reports the answer as evidence
        # (#489), which is why that one words its output as what the negative
        # withdraws rather than what it proves. Deliberately NOT tightened here:
        # `list_window_ids` raises on transport failure because it backs a liveness
        # probe, and this predicate has no such duty to its existing callers.
        try:
            probe = self._run(["has-session", "-t", f"={name}"], check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise TmuxError(f"{self._BINARY} has-session failed: {exc}") from exc
        return probe.returncode == 0

    def new_session(
        self, name: str, cwd: Path, cols: int | None = None, lines: int | None = None
    ) -> None:
        # Window 0 is a plain shell so the session survives task windows closing,
        # named like every other window bmad-loop creates (see _INITIAL_WINDOW_NAME).
        # It is also where server-start config output lands: task windows open
        # detached (new_window), so window 0 stays current and a failing config
        # `run` puts its view-mode here, not on a task pane (DW-635).
        # Geometry is pinned only when both dimensions are given (detached agent
        # sessions); the control session omits it and takes tmux's default size.
        geometry = ["-x", str(cols), "-y", str(lines)] if cols and lines else []
        self._tmux(
            "new-session",
            "-d",
            "-s",
            name,
            "-n",
            self._INITIAL_WINDOW_NAME,
            "-c",
            str(cwd),
            *geometry,
            # Same invocation, so a user config with `destroy-unattached on`
            # cannot destroy the detached session before bmad-loop's next verb
            # reaches it (#951). Session-local: the user's global stays.
            ";",
            "set-option",
            "-t",
            name,
            "destroy-unattached",
            "off",
        )

    def set_session_option(self, name: str, option: str, value: str) -> None:
        # set-option has no '=' exact-match form; callers pass a unique full
        # session name so plain-name targeting resolves it unambiguously.
        self._tmux("set-option", "-t", name, option, value)

    def kill_session(self, name: str) -> None:
        # Tolerant of the binary being absent / the session already gone: a
        # best-effort teardown backstop, never a hard failure.
        if not shutil.which(self._BINARY):
            return
        try:
            self._run(["kill-session", "-t", f"={name}"], check=False)
        except (subprocess.SubprocessError, OSError):
            pass

    def list_sessions(self) -> list[str]:
        # [] when the binary is missing, no server is running, or the query fails
        # — callers treat all three as "nothing live". The first two are answers
        # and stay silent; the third is a fault and says so (DW-458): the #419
        # removal guard reads this [] as "no live session", so a listing that
        # could not be taken would otherwise let delete/archive/clean remove a
        # run dir under a live session with nothing on record. Same lens and
        # same helper as session_options. "No server running" is in
        # _SESSION_GONE_STDERR, so a box with the binary and no server stays
        # quiet; tmux 3.7c words a socket FILE that does not exist as `error
        # connecting to <path> (No such file or directory)` instead, which is
        # deliberately not on the allowlist — a tmp cleaner can unlink a live
        # server's socket — so it warns until the first server of the boot
        # leaves its socket behind. psmux's list-sessions exits 0 even with no
        # sessions (source-read at v3.3.8), so it never reaches the warning.
        return self.list_sessions_reporting()

    def list_sessions_reporting(
        self, *, on_fault: Callable[[str], None] | None = None
    ) -> list[str]:
        # The body of list_sessions (see its comment), with the fault warning
        # routed to on_fault when given — the removal guard's warn sink, so a
        # TUI removal past a failed listing is not silent (DW-458 → DW-466).
        if not shutil.which(self._BINARY):
            return []
        try:
            proc = self._run(["list-sessions", "-F", "#{session_name}"], check=False)
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            # UnicodeError for the reason session_options names it.
            self._warn_unproven_listing("list-sessions", exc, on_fault)
            return []
        if proc.returncode != 0:
            self._warn_unproven_listing("list-sessions", proc, on_fault)
            if not self._is_partial_listing(proc):
                return []
        rows = proc.stdout.splitlines()
        self._warn_non_session_rows(rows, on_fault)
        return [row for row in rows if self._is_session_row(row)]

    def session_options(self, option: str) -> dict[str, str]:
        # Map session name -> value of ``option`` ("" when unset). Same missing
        # binary / no-server tolerance and fault warning as list_sessions().
        if not shutil.which(self._BINARY):
            return {}
        try:
            proc = self._run(
                ["list-sessions", "-F", f"#{{session_name}}\t#{{{option}}}"], check=False
            )
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            # UnicodeError for the reason list_window_ids names it: a leaf that
            # overrides _ERRORS back to a strict handler raises a ValueError-family
            # decode error neither other arm covers, and this method's contract is
            # warn-and-sentinel, never a raise.
            self._warn_unproven_listing("list-sessions", exc)
            return {}
        if proc.returncode != 0:  # no server / no sessions
            self._warn_unproven_listing("list-sessions", proc)
            if not self._is_partial_listing(proc):
                return {}
        rows = [line.partition("\t") for line in proc.stdout.splitlines()]
        self._warn_non_session_rows([name for name, _, _ in rows])
        return {name: value for name, _, value in rows if self._is_session_row(name)}

    def _is_partial_listing(self, proc: subprocess.CompletedProcess[str]) -> bool:
        # A non-zero list-sessions whose stdout still holds the servers that
        # answered: every non-empty stderr line names one that did not, in the
        # leaf's declared shape. Anything else on stderr (no server running, a
        # transport error) or none at all is not proof of that, so the caller
        # keeps its empty sentinel.
        lines = [line for line in proc.stderr.splitlines() if line.strip()]
        prefix = self._PARTIAL_LISTING_STDERR_PREFIX
        return bool(prefix and lines) and all(line.startswith(prefix) for line in lines)

    def _is_session_row(self, name: str) -> bool:
        # A session name is never empty, so an empty row is the listing's own
        # fault rather than a session; psmux prints one, at exit 0, for a server
        # that did not answer its 500 ms read (#919).
        return bool(name) and not name.startswith(self._NON_SESSION_ROW_PREFIXES)

    def _warn_non_session_rows(
        self, names: list[str], on_fault: Callable[[str], None] | None = None
    ) -> None:
        # A row the two session listings drop is a listing fault, not an
        # absence: report it through the one fault channel, keeping the names
        # that did answer.
        faulty = [name for name in names if not self._is_session_row(name)]
        if faulty:
            self._warn_unproven_listing("list-sessions", faulty, on_fault)

    # ------------------------------------------------- shell dialect seam

    # new_window / new_parked_window own the tmux argv construction and the
    # parked-window protocol; everything shell-*dialect* about them routes
    # through the hooks below so a non-POSIX leaf overrides string fragments,
    # never a contract method body. Defaults are POSIX sh, so a non-POSIX leaf
    # must override every hook whose default emits sh syntax: the three
    # fragments, _join_argv, _parked_trailer, and _shell_wrap.

    #: Fragments of the parked recipe. The banner line reads ``$ec`` verbatim
    #: and stays dialect-neutral only because every dialect of the family
    #: interpolates ``$ec`` inside its double-quoted strings — so an
    #: _EXIT_CAPTURE override MUST bind the variable ``ec``.
    _EXIT_CAPTURE = "ec=$?"
    _ECHO = "echo"
    # A variable name is required by POSIX `read`: dash (Debian/Ubuntu `sh`)
    # rejects a bare `read -r` with exit 2 at once, so the window closed the
    # moment its command ended instead of parking. bash's `$REPLY` default had
    # hidden that.
    _PARK = "read -r _"

    def _join_argv(self, argv: list[str]) -> str:
        """Render ``argv`` as one shell command line in this dialect."""
        return shlex.join(argv)

    def _source_prefix(self) -> str:
        """Dialect prelude prepended to a parked window's shell source.

        The recipe adds no separator, so an override must return ``""`` or a
        self-terminating statement ending in ``"; "``.
        """
        return ""

    def _shell_wrap(self, source: str) -> list[str]:
        # Explicit `sh -c` (the user's login shell may be fish) — the one place
        # a window's shell source is turned into a spawnable argv.
        return ["sh", "-c", source]

    def _parked_trailer(self, return_opt: str) -> str:
        # After the park, switch an attached client back to its origin pane.
        # `return_opt` names the per-window option; on its recorded value:
        #   - a pane target (backend-composed by current_return_target, replayed
        #     opaquely here — bare %N on tmux, =session:%N on psmux): switch
        #     that client back there (`switch-client -l` is a best-effort
        #     fallback when it is gone);
        #   - PARKED_RETURN_DETACH: detach the client so a blocking
        #     `tmux attach` returns and a suspended TUI resumes;
        #   - unset/empty: nobody attached interactively -> park as-is.
        # The tmux verbs are protocol-identical across the family; only the
        # surrounding control-flow syntax is dialect-specific.
        mux = self._BINARY
        return (
            f"ret=$({mux} show-options -wqv {shlex.quote(return_opt)} 2>/dev/null); "
            f'if [ "$ret" = "{PARKED_RETURN_DETACH}" ]; then {mux} detach-client 2>/dev/null; '
            'elif [ -n "$ret" ]; then '
            f'{mux} switch-client -t "$ret" 2>/dev/null || {mux} switch-client -l 2>/dev/null; '
            "fi"
        )

    def _window_launch(self, env: dict[str, str], command: str) -> list[str]:
        """Trailing ``new-window`` args: env injection plus the command itself.

        Part of the dialect seam because the env-injection *strategy* is
        dialect-coupled: bare ``-e`` flags plus the raw command here, an
        in-source prelude for a leaf whose shell wraps the command. The POSIX
        leaf (:class:`~.tmux_backend.TmuxMultiplexer`) adds its launch-pid
        prelude on top; this base stays dialect-neutral, so a leaf that
        overrides only :meth:`_shell_wrap` still gets a command its multiplexer
        runs under its own ``default-shell``.
        """
        env_args: list[str] = []
        for key, value in env.items():
            env_args += ["-e", f"{key}={value}"]
        return [*env_args, command]

    # ------------------------------------------------------------ windows

    def new_window(
        self, session: str, name: str, cwd: Path, env: dict[str, str], command: str
    ) -> str:
        # The launched pane's id comes back in the same create, so pane_target
        # pins exactly the pane this window started with, whatever splits or
        # swaps an operator or a hook makes before it is read (#948).
        # -d: the window opens detached, so window 0 stays current. A config
        # `run`/`run-shell` job still in flight from the server start reports
        # (view-mode) on the pane active when it ends; that must be the shell
        # window, never the agent's pane, whose wake nudges and answers a pane
        # mode would refuse (DW-635). In an unwatched session the window is
        # never selected here; an attach selects it (tui.launch.select_agent_window).
        # In a session a client was already watching, read before the create
        # (and after the launch argv is built, so a refused one spawns nothing),
        # it is selected below.
        launch = self._window_launch(env, command)
        watched = (self._session_clients(session) or 0) > 0
        raw = self._tmux(
            "new-window",
            "-d",
            "-t",
            f"={session}:",
            "-n",
            name,
            "-c",
            str(cwd),
            "-P",
            "-F",
            "#{window_id} #{pane_id}",
            *launch,
        )
        window_id, _, pane_id = raw.partition(" ")
        self._require_window_id(window_id, raw, session, name)
        panes = self._launched_panes()
        if pane_id.startswith("%"):
            panes[window_id] = pane_id
        else:
            # A restarted server can reuse the id: no stale pane may answer for it.
            panes.pop(window_id, None)
        if watched:
            # As a non-detached new-window would: an operator watching the run
            # follows each task instead of staying on the ``shell`` window the
            # previous task's exit dropped them on. A session with a client is
            # long past its server start, so no config job is left to land on
            # the task pane.
            self.select_window(self.target(session, window_id))
        return window_id

    def _session_clients(self, session: str) -> int | None:
        """Clients attached to ``session``, or None when the backend cannot say
        (new_window then reads the session as unwatched and leaves its window
        detached). Every None says why on stderr: an operator watching the run
        would otherwise stop following tasks with nothing to explain it."""
        probe = f"{self._BINARY} display-message #{{session_attached}} on {session}"
        try:
            proc = self._run(
                ["display-message", "-p", "-t", f"{self.target(session)}:", "#{session_attached}"],
                check=False,
            )
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            self._warn_detached(f"{probe} failed: {type(exc).__name__}: {exc}")
            return None
        text = proc.stdout.strip()
        if proc.returncode != 0:
            detail = proc.stderr.strip() or "no stderr"
            self._warn_detached(f"{probe} exited {proc.returncode}: {detail}")
            return None
        if not text.isdigit():
            self._warn_detached(f"{probe} answered {text!r}, not a client count")
            return None
        return int(text)

    @staticmethod
    def _warn_detached(reason: str) -> None:
        print(f"warning: {reason}; leaving its new window detached", file=sys.stderr)

    def new_parked_window(
        self, session: str, name: str, cwd: Path, argv: list[str], return_opt: str
    ) -> str:
        # Run argv, then park on a blocking read so the exit status stays
        # inspectable instead of tmux closing the window the moment the process
        # exits; the trailer (see _parked_trailer) then returns an attached
        # client to where it came from.
        source = self._source_prefix() + (
            f"{self._join_argv(argv)}; {self._EXIT_CAPTURE}; "
            f'{self._ECHO} "{PARKED_BANNER.format(ec="$ec")}"; '
            f"{self._PARK}; {self._parked_trailer(return_opt)}"
        )
        window_id = self._tmux(
            "new-window",
            "-d",
            "-P",
            "-F",
            "#{window_id}",
            "-t",
            f"={session}:",
            "-n",
            name,
            "-c",
            str(cwd),
            *self._shell_wrap(source),
        )
        self._require_window_id(window_id, window_id, session, name)
        return window_id

    def _require_window_id(self, window_id: str, raw: str, session: str, name: str) -> None:
        """Raise unless a ``new-window -P`` printed a window id. A non-zero exit
        already raised in :meth:`_tmux`; this is the exit-0 case. psmux reads a
        ``-n`` value that starts with ``-`` as an option, exits 0, prints
        nothing and creates no window (#1061). Any such silent exit 0 would
        otherwise hand the caller ``""``, a window id that later reads as a
        crashed session. The message claims only that creation is unconfirmed:
        a dropped reply can also exit 0 empty after a window was made."""
        if not window_id.startswith("@"):
            raise TmuxError(
                f"{self._BINARY} new-window -n {name!r} in session {session!r} exited 0 "
                f"but printed no window id ({raw!r}); window creation could not be confirmed"
            )

    def list_window_ids(self, session: str) -> list[str]:
        # display-message -t <dead-window> exits 0 with empty output, so list the
        # session's window ids and check membership instead.
        #
        # A failed listing must RAISE, not return []. window_alive() is the engine's
        # liveness probe; a sentinel [] would falsely read as "window dead -> session
        # crashed". The honest answer to "is it alive?" is "unknowable" ->
        # MultiplexerError. That covers the transport failures below (timeout /
        # missing binary / decode) AND a non-zero exit that does not prove the
        # session is gone (#525) — see _session_proved_gone for the discrimination
        # and why an exit code alone cannot make it. A session that really vanished
        # still returns [] (no exception): the prune must be able to report its
        # kills as removed rather than invent a phantom survivor.
        #
        # UnicodeError is a transport failure too. _run no longer decodes strictly
        # on any platform (_ERRORS is backslashreplace, #380), so this arm is now
        # defence for a leaf that overrides _ERRORS back to a strict handler: such
        # a decode raises a ValueError-family error that neither exception arm
        # above names. It stays because the seam-honesty contract above is what
        # callers rely on — prune_ctl_windows takes its post-kill verdict from this
        # probe and only a MultiplexerError lands the candidates in `unverifiable`
        # rather than aborting cleanup mid-receipt (#435).
        return [
            wid
            for row in self._list_session_rows(["list-windows"], session, "#{window_id}")
            for wid in row.split()
        ]

    def _list_session_rows(self, verb: list[str], session: str, fmt: str) -> list[str]:
        # The strict listing behind list_window_ids AND window_alive: one row
        # per listed object in `fmt`, [] only when the session is proved gone,
        # raising on everything else (the honesty contract above).
        try:
            probe = self._run([*verb, "-t", f"={session}", "-F", fmt], check=False)
        except (subprocess.TimeoutExpired, OSError, UnicodeError) as exc:
            raise TmuxError(f"{self._BINARY} {verb[0]} failed: {exc}") from exc
        if probe.returncode != 0:
            if self._session_proved_gone(probe):
                return []
            raise TmuxError(
                f"{self._BINARY} {verb[0]} on {session} exited {probe.returncode} "
                f"without proving the session gone: {probe.stderr.strip() or '(no stderr)'}"
            )
        rows = probe.stdout.splitlines()
        if not self._EMPTY_LISTING_IS_AN_ANSWER and not any(row.strip() for row in rows):
            raise TmuxError(
                f"{self._BINARY} {verb[0]} on {session} exited 0 with no rows, "
                "which this backend cannot tell from a dropped reply"
            )
        return rows

    def pipe_pane(self, window_id: str, log_file: Path) -> None:
        # A CLI that crashes on launch (bad args, instant auth failure) can take
        # its window down before pipe-pane attaches, which races as "can't find
        # window". That is not a setup failure, so tolerate it instead of raising
        # — but say so, or an empty run log is unexplainable.
        #
        # No `-o`: it toggles, so a pipe the user's config already opened on the
        # pane (an auto-logging hook) is closed and none opened, leaving the run
        # log empty (#947). Without it pipe-pane replaces the existing pipe.
        try:
            self._tmux("pipe-pane", "-t", window_id, f"cat >> {shlex.quote(str(log_file))}")
        except TmuxError as exc:
            print(
                f"warning: pipe-pane log capture failed for {window_id}: {exc}",
                file=sys.stderr,
            )

    def capture_pane(self, window_id: str) -> str:
        # `-p` prints the visible screen (no `-S`/`-E`, so no scrollback) to
        # stdout; a dead window or a transport fault raises TmuxError, which the
        # caller reads as "no match" (DW-350).
        return self._tmux("capture-pane", "-p", "-t", window_id)

    def _launched_panes(self) -> dict[str, str]:
        # Launched pane per window id, as new_window read it at create time;
        # per instance, created on first use (subclasses need not call
        # an __init__ for it).
        return vars(self).setdefault("_launched_pane_ids", {})

    def pane_target(self, window_id: str) -> str:
        # `<window>.%N` rather than a bare `%N`: psmux runs one server per session
        # and only reaches the right one through the session the window id
        # carries, and both backends resolve a `%N` pane slot by id (psmux 3.4.0
        # and tmux 3.4 measured). A pane index would drift with swap-pane, so
        # the id is what is kept. The launched pane is the window's FIRST pane, not its active one: an
        # operator who splits the window before this runs makes the split active
        # (display-message would answer it), while a split never takes the
        # lowest index (psmux 3.4.0 and tmux 3.4 list panes by index). A dead
        # window lists nothing, so no pane id is a failure too.
        if launched := self._launched_panes().get(window_id):
            return f"{window_id}.{launched}"
        rows = self._tmux("list-panes", "-t", window_id, "-F", "#{pane_index} #{pane_id}")
        panes = []
        for row in rows.splitlines():
            index, _, pane = row.partition(" ")
            if index.isdigit() and pane.startswith("%"):
                panes.append((int(index), pane))
        if not panes:
            raise TmuxError(f"no pane id for {window_id}: {rows!r}")
        return f"{window_id}.{min(panes)[1]}"

    def send_text(self, window_id: str, text: str) -> None:
        # A pane in copy or clock mode eats the keys: tmux swallows the text, and
        # psmux takes it as mode keys and leaves only the Enter (#949). Refuse
        # rather than leave the mode — that would yank an operator reading
        # scrollback. On psmux the flag is server-wide (psmux/psmux#828), which
        # still matches what it swallows.
        self._refuse_in_mode(window_id, "typing into it")
        self._tmux("send-keys", "-t", window_id, "-l", text)
        time.sleep(0.3)  # let the TUI ingest the paste before submitting
        self._tmux("send-keys", "-t", window_id, "Enter")

    def send_keys(self, target: str, *keys: str) -> None:
        # Key names, not text: no `-l`, so tmux and psmux look each one up as a
        # named key, and nothing is appended. Every key is checked before the
        # first is pressed, and a pane in a mode refuses as send_text does.
        if bad := [key for key in keys if key not in ALLOWED_KEYS]:
            raise TmuxError(f"refusing to send keys {bad!r}; allowed: {sorted(ALLOWED_KEYS)}")
        self._refuse_in_mode(target, "pressing keys in it")
        for key in keys:
            self._tmux("send-keys", "-t", target, key)

    def _refuse_in_mode(self, target: str, refused: str) -> None:
        """Raise when ``target``'s pane is in a mode, naming the mode and the way
        out: the refusal reaches the operator as a nudge's ``nudge-send-failed``
        crumb or the TUI answer's "keys not sent", and only a human may leave it.

        The mode a pane idles in is usually not one an operator chose: a user
        config whose ``run``/``run-shell`` fails or prints when a server starts
        shows that output in view-mode on whichever pane is active then. On a
        server bmad-loop itself started that is the session's ``shell`` window
        0 (task windows open detached), and a task window only when an attach
        selected it, or a task opened under an attached client, while the job
        was still running. The mode is read only on the refusal path, so a send
        keeps one probe; a reply that is not a mode name (an unread probe, or a
        backend that does not expand ``#{pane_mode}``) leaves the refusal
        unnamed."""
        if self._tmux("display-message", "-p", "-t", target, "#{pane_in_mode}") != "1":
            return
        try:
            mode = self._tmux("display-message", "-p", "-t", target, "#{pane_mode}")
        except TmuxError:
            mode = ""
        named = mode.endswith("-mode") and mode.replace("-", "").isalpha()
        raise TmuxError(
            f"{target} is in a pane mode{f' ({mode})' if named else ''}; not {refused}"
            " - press q in that window to leave the mode"
        )

    def kill_window(self, target: str) -> None:
        # Best-effort teardown: a hang / missing binary is no worse than the window
        # already being gone, so swallow to the documented no-op sentinel. A
        # non-zero exit still says so out loud — the return value stays None and
        # nothing raises — but only when the window the target names is still
        # there to leak.
        #
        # An ALREADY-GONE window exits non-zero too, and that is ordinary
        # teardown, not a fault — the DOMINANT case, not an edge one:
        # CodingCLIAdapter.run kills in a `finally` on every session, and a
        # session that completed by window death has nothing left to kill. The
        # return code cannot separate the two, so the survivor is what decides.
        # Replaying the failed target cannot decide it: a target the kill could
        # not resolve is a target a probe cannot resolve either, so a
        # same-target probe reads "gone" for the very failures it exists to
        # catch. For a session-qualified id target the session's OWN window
        # list answers instead — it resolves independently of the failed
        # target, and a leaked window is by definition still in it. So the
        # warning covers exactly the detectable leak class: the kill failed and
        # the window it named is still listed. A target that names no window at
        # all leaks nothing and stays silent. The probe is paid only on a
        # non-zero exit — which on psmux includes ordinary window-death
        # teardown, one listing alongside the ones the psmux override already
        # pays. An unreadable probe stays silent: this is a diagnostic, and
        # guessing would put the noise back on the path the probe exists to
        # clear.
        try:
            proc = self._run(["kill-window", "-t", target], check=False)
        except (subprocess.SubprocessError, OSError):
            return
        if proc.returncode == 0 or not self._window_survived_kill(target):
            return
        detail = proc.stderr.strip()
        print(
            f"warning: kill-window {target} exited {proc.returncode} and the window "
            f"is still alive{f': {detail}' if detail else ''}",
            file=sys.stderr,
        )

    def _window_survived_kill(self, target: str) -> bool:
        """Whether the window ``target`` names outlived a failed kill.

        False for both "provably gone" and "cannot tell" — the caller only warns,
        so an unanswerable probe must not manufacture a warning.
        """
        session, sep, window = target.partition(":")
        if sep and window.startswith("@"):
            # Membership is checked against both id shapes list_window_ids can
            # answer with: bare `@N` (this base) and session-qualified (the
            # psmux override qualifies to match its native_id form). Both are
            # rebuilt from the `=`-stripped session the listing was actually
            # asked for, never compared against the raw target: an exact-match
            # `=session:@N` target — the shape _option_scope also normalizes —
            # matches neither listed shape verbatim, and would read a survivor
            # as gone.
            session = session.removeprefix("=")
            try:
                live = self.list_window_ids(session)
            except TmuxError:
                return False
            return f"{session}:{window}" in live or window in live
        # An unqualified or name-token target carries no session to list, so
        # only the same-resolution probe remains: blind to a wrong-target leak,
        # but it still catches a kill that failed while the target resolves.
        # UnicodeError for the same reason list_window_ids names it: a leaf
        # overriding _ERRORS back to a strict codec raises a ValueError-family
        # decode error neither other arm covers, and this helper never raises.
        try:
            probe = self._run(["list-panes", "-t", target], check=False)
        except (subprocess.SubprocessError, OSError, UnicodeError):
            return False
        return probe.returncode == 0

    def window_pane_pids(self, target: str) -> list[int]:
        # Capability method (see the seam default): a transport failure, a dead
        # window, or unparsable output all degrade to the documented "unknown"
        # sentinel [] — this feeds the kill escalation, which must never be the
        # thing that raises.
        #
        # The [] stays, but a fault in it is not silent (DW-463): an unknown
        # answer makes kill() skip the straggler harvest and journal
        # `kill-escalated pids=[]`, which is indistinguishable from a pane with
        # no processes. A dead window is an ANSWER, and the dominant one —
        # kill() runs in a `finally` on every session, including those that
        # completed by window death — so a non-zero exit that proves the window
        # gone stays silent; every other non-zero exit warns.
        #
        # UnicodeError (a ValueError) is caught with the transport arms, as in
        # list_window_ids: a strict-codec leaf's decode fault is a failure to
        # read, not unparsable output.
        try:
            probe = self._run(["list-panes", "-t", target, "-F", "#{pane_pid}"], check=False)
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            self._warn_unknown_pane_pids(target, f"failed: {type(exc).__name__}: {exc}")
            return []
        if probe.returncode != 0:
            if not self._window_proved_gone(probe):
                self._warn_unknown_pane_pids(
                    target,
                    f"exited {probe.returncode} without proving the window gone: "
                    f"{probe.stderr.strip() or '(no stderr)'}",
                )
            return []
        try:
            return [int(line) for line in probe.stdout.split()]
        except ValueError as exc:
            self._warn_unknown_pane_pids(target, f"answered unparsable output: {exc}")
            return []

    def _warn_unknown_pane_pids(self, target: str, outcome: str) -> None:
        print(
            f"warning: {self._BINARY} list-panes on {target} {outcome}; "
            "reading its pane pids as unknown",
            file=sys.stderr,
        )

    def list_windows(self, session: str, fields: list[str]) -> list[tuple[str, ...]]:
        # No missing-binary pre-gate here, deliberately, unlike list_sessions /
        # session_options: those two answer "what exists" and may decide that from
        # the ambient PATH, but this one is reached with a session already in hand
        # and its answer must come from _run — the one spawn primitive the seam
        # documents. A `shutil.which` short-circuit ahead of it returns the
        # sentinel without consulting the transport at all, so an injected _run is
        # never asked, and the behavior silently diverges by whether the binary
        # happens to be on THIS box's PATH. The no-multiplexer silence this was
        # reaching for is gated inside _warn_unproven_listing instead, where it
        # costs a failed exec and nothing else.
        fmt = "\t".join(f"#{{{field}}}" for field in fields)
        try:
            probe = self._run(["list-windows", "-t", f"={session}", "-F", fmt], check=False)
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            # UnicodeError as in session_options: a strict-codec leaf must get the
            # documented sentinel, not a raw decode error out of a best-effort op.
            self._warn_unproven_listing("list-windows", exc)
            return []
        if probe.returncode != 0:
            self._warn_unproven_listing("list-windows", probe)
            return []
        rows: list[tuple[str, ...]] = []
        for line in probe.stdout.splitlines():
            # Bounded split, so the LAST field may itself contain tabs. An
            # unbounded split turns a row whose last field carries arbitrary
            # text into extra parts that the slice below then truncates,
            # silently corrupting the value. Callers requesting a free-text
            # field must therefore ask for it last; every current caller does.
            # This is the seam's standing contract, not a fix for one caller:
            # no field requested today can hold a tab — PROJECT_OPTION is a
            # digest and window names carry a shape-validated run id — so the
            # bound is here for the next free-text field rather than these.
            # (A newline in a value still splits the row, which no parse here
            # can undo; runs.project_tag's digest is what keeps the tag clear
            # of one.)
            parts = line.split("\t", len(fields) - 1)
            parts += [""] * (len(fields) - len(parts))  # tolerate unset trailing fields
            rows.append(tuple(parts[: len(fields)]))
        return rows

    def window_alive(self, session: str, window_id: str) -> bool:
        # Membership alone is not liveness: a user config with `remain-on-exit
        # on` keeps an exited CLI's window listed with a dead pane, so window
        # death never fires and the session stalls instead of crashing (#950).
        # list_window_ids stays pure membership — prune kill verdicts read it,
        # and a dead-but-listed window is still there to kill. Every pane is
        # read, not list-windows' active-pane `#{pane_dead}`: a user's split
        # whose exited pane is active must not declare the CLI beside it dead.
        rows = self._list_session_rows(["list-panes", "-s"], session, "#{window_id} #{pane_dead}")
        # The rows carry bare `@N` ids, while a backend may mint session-qualified
        # ones (`session:@N`, as psmux does) through its own new_window and
        # list_window_ids. A tmux window id never holds a `:`, so the bare id is
        # what follows the last one.
        bare = window_id.rpartition(":")[2]
        # Only an explicit `1` is dead, as on a backend that leaves the field empty.
        return any(row.split()[:1] == [bare] and row.split()[1:2] != ["1"] for row in rows)

    def select_window(self, target: str) -> None:
        # Best-effort focus change: swallow a transport failure to the no-op sentinel.
        try:
            self._run(["select-window", "-t", target], check=False)
        except (subprocess.SubprocessError, OSError):
            pass

    def rename_window(self, target: str, name: str) -> None:
        # Checked, unlike select_window: the caller must be able to say the
        # rename did not land, so every failure raises the seam type. The new
        # name sticks on both binaries with no option write: measured on tmux
        # 3.8, rename-window turns the window's `automatic-rename` off, and
        # psmux 3.4.0 sets the window's `manual_rename` flag (the one its
        # automatic rename skips). Both expand `#{...}` in the name as a
        # format, so a caller passes a name with no `#` in it.
        try:
            proc = self._run(["rename-window", "-t", target, name], check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            raise TmuxError(f"{self._BINARY} rename-window on {target} failed: {exc}") from exc
        if proc.returncode != 0:
            raise TmuxError(
                f"{self._BINARY} rename-window on {target} exited {proc.returncode}: "
                f"{proc.stderr.strip() or '(no stderr)'}"
            )

    def set_window_option(self, target: str, option: str, value: str) -> None:
        try:
            self._run(["set-option", "-w", "-t", target, option, value], check=False)
        except (subprocess.SubprocessError, OSError):
            pass

    def unset_window_option(self, target: str, option: str) -> None:
        try:
            self._run(["set-option", "-wu", "-t", target, option], check=False)
        except (subprocess.SubprocessError, OSError):
            pass

    def show_window_option(self, target: str, option: str) -> str:
        # "" reads as "option unset" — the sentinel for a hang too, but not a
        # silent one (DW-463): the psmux `@`-option channel already warns on its
        # transport failure, and this is the same fold one layer down.
        #
        # A non-zero exit warns too unless it proves the session gone. `-q`
        # makes every target-level miss exit 0 — measured on tmux 3.7c, an unset
        # option, a dead `@N` window and a missing session all answer rc 0 with
        # nothing printed — so a non-zero exit can only come from reaching the
        # server at all. "No server running" is an answer (the window went with
        # its server, and unset is right); anything else — a connect error, a
        # refused auth — is a read that never happened.
        try:
            proc = self._run(["show-options", "-wqv", "-t", target, option], check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            self._warn_unread_window_option(target, option, f"{type(exc).__name__}: {exc}")
            return ""
        if proc.returncode != 0:
            if not self._session_proved_gone(proc):
                self._warn_unread_window_option(
                    target,
                    option,
                    f"exited {proc.returncode}: {proc.stderr.strip() or '(no stderr)'}",
                )
            return ""
        return proc.stdout.strip()

    def _warn_unread_window_option(self, target: str, option: str, detail: str) -> None:
        # Worded like the psmux channel's own warning, so the two layers of the
        # same read read alike.
        print(
            f"warning: show-options {option} failed on {target}; treating as unset: {detail}",
            file=sys.stderr,
        )

    # ----------------------------------------------------- client / attach

    def attach_target_argv(self, target: str) -> list[str]:
        # Inside tmux, nesting an attach is refused, so switch this client
        # instead (a `switch-client -l` brings it back).
        if os.environ.get("TMUX"):
            return [self._BINARY, "switch-client", "-t", target]
        return [self._BINARY, "attach", "-t", target]

    def current_pane_id(self) -> str | None:
        return self._display_message("#{pane_id}")

    def current_window_id(self) -> str | None:
        return self._display_message("#{window_id}")

    def current_session(self) -> str | None:
        return self._display_message("#{session_name}")

    def _display_message(self, fmt: str) -> str | None:
        """Resolve a tmux format string against this process's client, or None
        when not inside tmux / tmux is unavailable. The TMUX guard is what makes
        "not inside" honest: against a live server, display-message would answer
        for some OTHER client's session and misreport a plain shell as being
        inside tmux — callers (in_ctl_session, the attach return-pane recording)
        branch on exactly that distinction.

        A transport fault also answers None, but says so (DW-463): inside tmux
        None reads as "not attached", which sends ``return_attached_client``
        down the attended path without a word. The not-inside and non-zero
        (dead pane) Nones are answers and stay silent."""
        if not os.environ.get("TMUX"):
            return None
        try:
            proc = self._run(["display-message", "-p", fmt], check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            self._warn_unanswered_display(fmt, exc)
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    def _warn_unanswered_display(self, fmt: str, exc: BaseException) -> None:
        print(
            f"warning: {self._BINARY} display-message {fmt} failed: "
            f"{type(exc).__name__}: {exc}; answering as not inside {self._BINARY}",
            file=sys.stderr,
        )

    def detach_client(self) -> bool:
        # Returns True iff a client was detached; a transport failure didn't
        # detach anything, so False is the honest answer.
        try:
            proc = self._run(["detach-client"], check=False)
        except (subprocess.SubprocessError, OSError):
            return False
        return proc.returncode == 0

    def _attached_here(self) -> int | None:
        """Clients attached to this process's session, or None when tmux cannot
        say. Only :meth:`switch_client`'s failure path needs it, so it is read
        after the verb — nothing moved on that path, and the success path pays
        no probe at all."""
        text = self._display_message("#{session_attached}")
        return int(text) if text is not None and text.isdigit() else None

    def switch_client(self, target: str, last_fallback: bool = False) -> bool | None:
        # rc 0 is a real move and needs no gate: tmux runs one server, and it
        # refuses rather than no-ops when there is nobody to move.
        #
        # A nonzero rc is where the exit code stops being the whole answer. It
        # is TWO facts wearing one code — a target this client cannot reach, and
        # no client here at all — and only the first is the seam's False.
        # Measured on tmux 3.7c from inside a pane whose server had no attached
        # client: `-t <live session>`, `-t <other session>`, `-l` and `-t
        # <nonexistent>` ALL exit 1 with "no current client". So a bare rc would
        # answer False — "no switch, and the client is still here" — for the one
        # state where there is no client here at all, which is #659's hazard on
        # the default backend. The attached count is what separates them, the
        # same gate the psmux leaf applies to its own rc.
        #
        # A TIMEOUT is neither: the server may have completed the switch before
        # the wait expired, so False would report a human still watching a
        # window the client has already left. A spawn-level fault IS the joint
        # claim — proof the verb never ran, so nothing moved.
        try:
            proc = self._run(["switch-client", "-t", target], check=False)
            if proc.returncode == 0:
                return True
            if last_fallback and self._run(["switch-client", "-l"], check=False).returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            return None
        except (subprocess.SubprocessError, OSError):
            return False
        attached = self._attached_here()
        if attached is None or attached == 0:
            # Unreadable and zero part company as facts and meet as verdicts:
            # neither can vouch that a human is still in front of this window.
            return None
        return False

    def available(self) -> bool:
        return shutil.which(self._BINARY) is not None

    def version(self) -> str | None:
        # Every exit path rewrites the diagnostic, so it always describes THIS
        # call (the seam's read-it-after-version rule) — a probe that recovers
        # must not leave the old failure standing for `mux` to warn about.
        self._version_error = None
        if not shutil.which(self._BINARY):
            return None
        try:
            raw = self._tmux("-V")
        # UnicodeError is in the list for a leaf that overrides _ERRORS back to a
        # strict handler. _run decodes with the leaf's _ENCODING (the LOCALE
        # codec where that is None), but no longer strictly on any platform
        # (_ERRORS is backslashreplace, #380), so an undecodable byte — a corrupt
        # install, or a binary emitting text in another encoding, exactly what
        # this diagnostic exists for — now degrades to a \xNN escape rather than
        # raising. Where a leaf does restore strictness it is a ValueError,
        # outside the SubprocessError/OSError family, so it would escape as a raw
        # crash for every caller above to guard; this arm keeps that closed.
        except (MultiplexerError, subprocess.SubprocessError, OSError, UnicodeError) as exc:
            # None stays the seam's answer, but the identity of the failure is
            # what separates a crashing binary from one that reports no version
            # (#428). On the nonzero-exit arm _run has already folded the probe's
            # stderr into the TmuxError text, so str(exc) carries it; the other
            # arms carry only the failure itself, which is all there is to carry.
            self._version_error = str(exc)
            return None
        # The seam promises one line (TerminalMultiplexer.version). `-V` is one
        # line on tmux, two on psmux (a `tmux X.Y.Z` compat line then its own),
        # so fold rather than truncate — the tail is what names psmux as the
        # answering binary. Order is load-bearing: PsmuxMultiplexer.available()
        # parses the compat segment with an anchored match, so the first
        # segment must stay first.
        return fold_version(raw)

    def version_error(self) -> str | None:
        return self._version_error
