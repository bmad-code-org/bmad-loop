"""Terminal-multiplexer seam.

The coding-CLI adapter (:class:`~.base.CodingCLIAdapter`) abstracts *which CLI*
to drive and how its prompts/hooks work. This module abstracts the orthogonal
**transport** axis: how sessions, windows, and panes are created, observed, and
torn down. The bundled backends are tmux
(:class:`~.tmux_backend.TmuxMultiplexer`) and the native-Windows psmux
(:class:`~.psmux_backend.PsmuxMultiplexer`); every other backend lives out-of-tree
(the reference is the herdr adapter, https://github.com/pbean/bmad-loop-adapter-herdr)
and slots in without the rest of the codebase shelling out to ``tmux`` directly.

``TerminalMultiplexer`` is the contract a backend author implements. Operation
names mirror today's call sites verbatim so the migration is mechanical. Backends
register themselves through :func:`register_multiplexer` (bundled ones from
:func:`_load_builtin_backends`, which :func:`register_multiplexer` seeds first so
a bundled name keeps first-wins no matter who registers earliest; out-of-tree
ones at import time — usually the ``bmad_loop.mux_backends`` entry-point scan in
:func:`_load_external_backends`, so a pip/uv co-installed adapter package is
selectable with no config step, but *any* import reaches it, a plugin's
``[python]`` module included); the process-wide backend is selected by registry
and returned by :func:`get_multiplexer`.

Selection precedence (issue #87): the ``BMAD_LOOP_MUX_BACKEND`` env var, then the
policy ``[mux] backend`` choice (installed once per CLI invocation via
:func:`configure_multiplexer`), then the platform default when registered and
available, then the first registered backend that matches the platform and is
available, then the historical fallback (first platform match regardless of
availability, bottoming out at tmux). :func:`detect_multiplexers` enumerates the
registry for ``bmad-loop mux`` and the ``validate`` preflight.
"""

from __future__ import annotations

import functools
import importlib.metadata
import re
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, final

from .. import envvars
from .entrypoints import record_load_error


class MultiplexerError(Exception):
    """A transport-backend operation failed. Backends raise a subclass (e.g.
    :class:`~.tmux_backend.TmuxError`) so call sites can catch the seam-level type
    without importing a backend."""


# The line a :meth:`TerminalMultiplexer.new_parked_window` window prints once its
# command has exited, right before it parks; ``{ec}`` is the exit status. The
# ctl-window prune reads it back (:func:`parked_screen`) to tell a parked window
# from one whose command is still running, which neither the pane's pid nor its
# current command can: both name the parking shell either way (#876).
PARKED_BANNER = "[bmad-loop exited {ec} — press enter]"
# The named keys :meth:`TerminalMultiplexer.send_keys` may press. Closed on
# purpose: an operator answering a parked prompt from the dashboard (#855) needs
# only confirm (Enter) and decline (Escape), and a backend refuses anything else
# rather than typing a key it was never asked to vouch for.
ALLOWED_KEYS: Final = frozenset({"Enter", "Escape"})
# Matched against the screen with all whitespace removed (see parked_screen).
# The dash, and only these spellings of it: the real em dash; its UTF-8 bytes
# read as cp1252 (`â€”`); the escapes of the capture's backslashreplace decode,
# UTF-8 under an ASCII locale (`\xe2\x80\x94`) or a cp1252 dash under UTF-8
# (`\x97`). No wildcard: any other token between the exit status and "press
# enter" is not our banner, and reading it as one would kill a live window.
_PARKED_DASHES = ("—", "â€”", r"\xe2\x80\x94", r"\x97")
_PARKED_BANNER_TAIL_RE = re.compile(
    r"\[bmad-loopexited-?\d+(?:"
    + "|".join(re.escape(dash) for dash in _PARKED_DASHES)
    + r")pressenter\]\Z"
)


def parked_screen(screen: str) -> bool:
    """True when a :meth:`TerminalMultiplexer.capture_pane` screen shows a parked
    window: the visible text ENDS with :data:`PARKED_BANNER`. Anything else — a
    running command, one not yet started, a banner followed by later output —
    reads as not parked.

    Whitespace, row breaks included, is dropped before matching, so the banner
    still matches when a pane narrower than it wraps it across rows (capture
    reports physical rows, trailing spaces trimmed) or when the command's last
    output had no newline and the banner was printed onto the same row.

    The ceiling, kept on purpose: a command that is still running and whose
    visible screen ends with that exact text reads as parked. A flag the
    wrapper sets after its command exits would close that, but psmux has no
    per-window option to carry it (#310)."""
    return _PARKED_BANNER_TAIL_RE.search("".join(screen.split())) is not None


def parse_target(target: str) -> tuple[str, str | None] | None:
    """Decode a seam-canonical window target (see :meth:`TerminalMultiplexer.target`).

    Returns ``(session, window)`` for a canonical ``=session[:window]`` token —
    ``window`` is None when absent *or* empty, so ``"=s"`` and ``"=s:"`` both
    decode to ``("s", None)`` — or None when ``target`` does not start with
    ``=``: a backend-native id (``"@1"``, ``"%3"``, ``"w1:p1"``, ...) the caller
    resolves itself. The window part is everything after the *first* ``:``;
    that split is safe because bmad-loop mints window names
    (``<kind>-<run_id>``) that never contain ``:``. Provided so a backend whose
    native addressing differs decodes the grammar with one tested helper
    instead of re-deriving it (see the herdr backend's ``_parse_target``)."""
    if not target.startswith("="):
        return None
    session, _, window = target[1:].partition(":")
    return (session, window or None)


@final
class Unset:
    """The type of :data:`UNSET`: a variable confirmed absent for new panes, as
    answered by :meth:`TerminalMultiplexer.inherited_env`. Its own type rather
    than ``""`` because absent and set-to-empty are different inputs to the
    state-root cascade (an absent ``HOME`` takes the passwd fallback, an empty
    one names ``/``). Compare with ``is UNSET``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


#: The one :class:`Unset` instance.
UNSET: Final = Unset()


class TerminalMultiplexer(ABC):
    """Transport backend for agent sessions: sessions, windows, and clients.

    A backend must shell out to (or otherwise drive) exactly one multiplexer and
    nothing else — it is the single place POSIX-shell / tmux knowledge is allowed
    to live. The full surface below is the contract; Phase 1 wired only the subset
    the generic adapter needs, and Phase 2 fills in the rest as ``runs.py``,
    ``tui/launch.py``, ``probe.py``, and ``tui/data.py`` migrate onto it.
    """

    # ------------------------------------------------------------ targets

    def target(self, session: str, window: str | None = None) -> str:
        """Format the seam-canonical target token for ``session`` (optionally
        one of its windows, *by name*). The default grammar is
        ``=session[:window]`` — historically tmux's exact-match syntax, now
        owned by the seam: every target-taking method below accepts both this
        token and the backend's native ids, and :func:`parse_target` is the
        matching decoder. Backends MAY override to emit native ids, but the
        result must stay a stable *by-name* reference: callers format targets
        ahead of use (e.g. a parked window's return target), so eager
        resolution to a live native id can go stale — keeping the token
        symbolic and resolving lazily at use time is the recommended default."""
        return f"={session}:{window}" if window else f"={session}"

    # ----------------------------------------------------------- sessions

    def session_name_key(self, name: str) -> str:
        """Canonical comparison key for a session name on this transport: two
        names denote the same live session exactly when their keys are equal.

        Identity by default — tmux resolves session names case-sensitively
        (measured on 3.4: ``bmad-loop-ctl`` and ``bmad-loop-CTL`` coexist), so
        exact comparison is the truth there. A transport that resolves names
        through a case-folding store overrides (psmux: the registry is a
        directory of per-session files opened by name, and NTFS opens names
        case-insensitively). Non-abstract so released out-of-tree backends
        keep their exact-comparison behavior unchanged.

        This is where "are these the same session name?" gets its answer:
        core must never decide it with a constant, because the same fold that
        is required on one transport destroys data on the other — a
        case-variant agent session discounted as "the control session" on
        tmux is a genuinely live session whose run dir then gets deleted."""
        return name

    @abstractmethod
    def has_session(self, name: str) -> bool:
        """True iff a session named exactly ``name`` exists.

        Weak False (#489): a False means the backend did not *confirm* the
        session, not that it provably no longer exists — implementations map
        any failed lookup ("no such session", "no server running", a target
        the grammar could not parse) to False alike. A transport failure
        (the backend could not be asked at all) raises ``MultiplexerError``
        rather than returning False. Callers that surface a False as
        evidence must word it as what the negative withdraws, not what it
        proves — see ``escalation.session_failure_reason``."""

    @abstractmethod
    def new_session(
        self, name: str, cwd: Path, cols: int | None = None, lines: int | None = None
    ) -> None:
        """Create a detached session with a single shell window rooted at ``cwd``.
        When ``cols``/``lines`` are given the session is pinned to that geometry
        (agent sessions are observed detached, so their pane size must be fixed);
        omit both for a session whose size is irrelevant (e.g. the control session,
        which is only ever attached, and an attaching client resizes it anyway)."""

    @abstractmethod
    def kill_session(self, name: str) -> None:
        """Kill the named session (tolerant of it already being gone)."""

    @abstractmethod
    def list_sessions(self) -> list[str]:
        """Names of all live sessions."""

    def list_sessions_reporting(
        self, *, on_fault: Callable[[str], None] | None = None
    ) -> list[str]:
        """:meth:`list_sessions`, with a fault the listing folds into ``[]``
        handed to ``on_fault`` instead of the backend's own channel.

        A backend that answers a failed listing with ``[]`` — the bundled
        tmux family does, warning on stderr (DW-458) — makes that fault look
        like "no live session" to a caller that cannot read stderr: the TUI,
        where Textual captures it for the app's whole run, and whose removal
        guard reads the listing (DW-466). Given a sink, such a backend calls it
        with a one-line description of the fault (no ``warning:`` prefix, no
        consequence clause — the caller states its own) and does NOT also warn
        on its own channel: one route per frontend. ``None`` keeps the
        backend's own channel, so ``list_sessions()`` and
        ``list_sessions_reporting()`` answer and warn alike. An answer —
        a missing multiplexer, no server running — is not a fault and reaches
        neither.

        Non-abstract, and a method of its own rather than a keyword on
        :meth:`list_sessions`, so released out-of-tree backends keep working
        unchanged: an override declared ``list_sessions(self)`` cannot take a
        keyword core would pass it, and this default never passes one. It
        reports nothing, which is right for a backend that raises
        :class:`MultiplexerError` on a failed listing (the caller hears it as
        the raise). A backend that folds a fault into ``[]`` overrides this."""
        return self.list_sessions()

    @abstractmethod
    def session_options(self, option: str) -> dict[str, str]:
        """Map of session name -> value of ``option`` across all sessions."""

    @abstractmethod
    def set_session_option(self, name: str, option: str, value: str) -> None:
        """Set a user option on the named session. A transport failure raises
        :class:`MultiplexerError` — unlike :meth:`set_window_option`, this write
        is not best-effort.

        A backend may still refuse a *value* it cannot carry to its server
        verbatim (psmux does): it warns, leaves the option unset, and returns
        without raising, because a value stored corrupted is worse than one
        never stored. So read an unset option as "no answer" — never as proof
        that nothing was ever written."""

    # ------------------------------------------------------------ windows

    @abstractmethod
    def new_window(
        self, session: str, name: str, cwd: Path, env: dict[str, str], command: str
    ) -> str:
        """Create a window running ``command`` (with ``env`` layered on) in
        ``session``, rooted at ``cwd``. Returns the backend-native window id.
        Never returns an empty id: a backend that reports success without
        naming a window raises :class:`MultiplexerError`.

        That id is **opaque to core**: it is replayed verbatim as the ``-t``
        target of :meth:`pipe_pane`, :meth:`send_text`, :meth:`kill_window` and
        :meth:`window_pane_pids`, and membership-tested against
        :meth:`list_window_ids` — never parsed, and never re-composed through
        :meth:`target`. So a backend MAY return an already-qualified target
        instead of a bare id (psmux returns ``session:@N``), provided
        :meth:`list_window_ids` emits the identical form — see its symmetry
        rule.

        ``command`` is a POSIX shlex-joined argv string, not a shell line:
        shell-operator behavior (``&&``, ``|``, ...) is backend-defined —
        one backend may hand the string to a shell, another may shlex
        re-split it into literal argv — so callers must not rely on it."""

    @abstractmethod
    def new_parked_window(
        self, session: str, name: str, cwd: Path, argv: list[str], return_opt: str
    ) -> str:
        """Create a window that runs ``argv`` then *parks* — waiting on a key so
        the exit status stays inspectable instead of the window closing the moment
        the process exits — and finally returns an attached client to its origin
        (keyed by the per-window ``return_opt``). Returns the native window id.
        Never returns an empty id: a backend that reports success without
        naming a window raises :class:`MultiplexerError`.

        On reaching the park the window prints :data:`PARKED_BANNER` as its last
        line, readable through :meth:`capture_pane`; that is what lets the
        ctl-window prune close a parked window and leave a running one alone. A
        backend that parks without it, or cannot capture, gets its windows kept
        and reported, never closed.

        That id is **opaque to core** exactly as :meth:`new_window`'s is, so a
        backend MAY return an already-qualified target rather than a bare id
        (psmux returns ``session:@N``) — and an obligation follows from that
        choice here too, a different pairing than :meth:`new_window`'s: for the
        form it binds the id to, see :meth:`list_window_ids`'s note on #482."""

    @abstractmethod
    def list_window_ids(self, session: str) -> list[str]:
        """Native ids of every window in ``session`` (empty if it is gone).

        SYMMETRY RULE: these must be the *same id form* :meth:`new_window`
        returns, because :meth:`window_alive` starts from membership in this
        list. A backend that qualifies one side and not the other reads every
        live window as instantly dead. The form itself is the backend's own —
        psmux emits ``session:@N`` because its ids are minted per server (one
        server per session), so a bare ``@N`` replayed as a ``-t`` target
        routes by the *caller's* server instead of the owning one.

        :meth:`new_parked_window` is outside *this* list's rule. To preserve
        #482's unambiguous lookup, however, its id must match the ``window_id``
        column of :meth:`list_windows` (psmux qualifies both, #291). A backend
        that diverges remains usable, but falls back to the ambiguous by-name
        lookup whenever several kinds share a run id.

        Raises :class:`MultiplexerError` whenever the listing could not be TAKEN
        — a transport failure (timeout / missing binary) or a query that failed
        without proving the session gone: an empty list means "no windows" and
        must not be conflated with "couldn't ask", because this op backs the
        engine's liveness probe (:meth:`window_alive`).

        So ``[]`` carries a positive claim, not a shrug: the backend either
        listed the session's windows and found none, or established that the
        session no longer exists. A backend answering over a server therefore
        owes callers a discrimination — a server that errors while its windows
        are alive must not answer ``[]`` (#525). Which conditions PROVE absence
        is the backend's own question: the exit code alone does not decide it,
        and neither does a confirming :meth:`has_session`, whose False is
        weaker than it looks (see its note)."""

    @abstractmethod
    def list_windows(self, session: str, fields: list[str]) -> list[tuple[str, ...]]:
        """One tuple per window in ``session``, each holding the requested
        backend fields in order. Best-effort: returns ``[]`` on a transport
        failure OR a failed query (unlike :meth:`list_window_ids`, this is
        metadata, not a liveness probe, so a sentinel is safe — the answer
        degrades toward doing nothing, never toward claiming a death or a
        kill). A backend SHOULD still say on stderr when the failure did not
        prove the session gone, so an every-call failure is not silent (#525).

        A ``window_id`` column carries the same id form :meth:`current_window_id`
        AND :meth:`list_window_ids` return; core compares all three directly. The
        second pairing is load-bearing for the ctl-window prune's kill verdict,
        which is a membership test of this column against that listing
        (:func:`bmad_loop.tui.launch.prune_ctl_windows`): a backend that
        qualifies one side and not the other reports every killed window as
        verifiably gone — silently, and in the optimistic direction the verdict
        exists to remove (#435)."""

    @abstractmethod
    def window_alive(self, session: str, window_id: str) -> bool:
        """True iff ``window_id`` is still a window of ``session`` whose pane is
        alive. A window the multiplexer keeps listed after its pane exited (a
        user's ``remain-on-exit on``) is NOT alive: the CLI is gone (#950). That
        is the one place this differs from membership in :meth:`list_window_ids`,
        which still lists such a window.

        May raise :class:`MultiplexerError` when liveness is unknowable — a
        transport timeout / missing binary, or any other failure to take the
        listing this liveness test reads (see :meth:`list_window_ids`).
        Callers must treat that as "don't know", not "dead", and must not tear
        down a possibly-working session on it. Reachable in ordinary operation,
        not only under a hung binary: a live server that refuses or drops the
        query answers here (#525)."""

    @abstractmethod
    def kill_window(self, target: str) -> None:
        """Kill the targeted window (tolerant of it already being gone, and a
        no-op on a transport failure). ``target`` is a :meth:`target` token or
        a backend-native window id."""

    @abstractmethod
    def select_window(self, target: str) -> None:
        """Make ``target`` the current window of its session (best-effort: a no-op
        on a transport failure). ``target`` is a :meth:`target` token or a
        backend-native window id."""

    def rename_window(self, target: str, name: str) -> None:
        """Rename the targeted window to ``name``, so a later by-name lookup
        (the TUI's ``<kind>-<run_id>`` control-window scan) finds it under the
        new one. ``target`` is a :meth:`target` token or a backend-native
        window id. The name must stick: a multiplexer that auto-renames
        windows must not rename this one back.

        CHECKED, unlike :meth:`select_window`: a rename that did not land
        raises :class:`MultiplexerError`, so the caller can say the window is
        still under its old name.

        NON-abstract so released out-of-tree backends keep working unchanged:
        the default raises :class:`MultiplexerError` ("cannot rename"), which
        the caller reads as a rename that did not land. A backend that can
        rename a window overrides this."""
        raise MultiplexerError(f"{type(self).__name__} cannot rename a window")

    @abstractmethod
    def set_window_option(self, target: str, option: str, value: str) -> None:
        """Set a user option on the targeted window (best-effort: a no-op on a
        transport failure). ``target`` is a :meth:`target` token or a
        backend-native window id.

        The contract is the (window, option) keying, not the storage: a backend
        without per-window option scope may key the value however it likes
        (psmux does), so read it back only through :meth:`show_window_option`
        or :meth:`list_windows`, never by running the multiplexer's own option
        verbs by hand."""

    @abstractmethod
    def unset_window_option(self, target: str, option: str) -> None:
        """Remove a user option from the targeted window (so a later read sees it
        as unset, not as an empty value). Best-effort: a no-op on a transport
        failure. ``target`` is a :meth:`target` token or a backend-native
        window id."""

    @abstractmethod
    def show_window_option(self, target: str, option: str) -> str:
        """Value of a user option on the targeted window ('' if unset, and '' on a
        transport failure). ``target`` is a :meth:`target` token or a
        backend-native window id."""

    @abstractmethod
    def pipe_pane(self, window_id: str, log_file: Path) -> None:
        """Tee the window's pane output to ``log_file`` (tolerant of the window
        having already died). ``window_id`` may also be a :meth:`pane_target`."""

    @abstractmethod
    def send_text(self, window_id: str, text: str) -> None:
        """Send ``text`` literally to the window, then submit it (Enter).

        ``window_id`` may also be a :meth:`pane_target`. Raises
        :class:`MultiplexerError` instead of typing when the target pane is in a
        mode (copy, clock, ...) that would swallow the keys (#949): an
        undelivered nudge must not read as a delivered one."""

    def pane_target(self, window_id: str) -> str:
        """A ``-t`` target that keeps naming the pane ``window_id`` was launched
        in, even after an operator splits the window and another pane becomes
        active (#948). Resolve it right after :meth:`new_window`, while the
        launched pane is the only one. Opaque like the window id; accepted by
        :meth:`pipe_pane`, :meth:`send_text` and :meth:`capture_pane`.

        NON-abstract so released out-of-tree backends keep working unchanged:
        the default answers the window id itself, i.e. the window's active pane
        as before. Raises :class:`MultiplexerError` when the pane cannot be
        resolved."""
        return window_id

    def capture_pane(self, window_id: str) -> str:
        """The window's VISIBLE screen as plain text, one line per row — what an
        operator attached to it would see right now, not its scrollback.

        Read by the generic adapter only at the instant a stall wake nudge is
        about to be typed (DW-350): a screen showing a prompt only a human should
        answer withholds the nudge, whose trailing Enter could confirm it. Pure
        observation — any failure there degrades to "no match" and the nudge
        goes out as it always did.

        NON-abstract so released out-of-tree backends keep working unchanged:
        the default raises :class:`MultiplexerError` ("cannot capture"), which
        the caller treats exactly like a clean screen. A backend that can read
        its pane overrides this."""
        raise MultiplexerError(f"{type(self).__name__} cannot capture a pane's visible screen")

    def send_keys(self, target: str, *keys: str) -> None:
        """Press each named key of ``keys`` in order in the pane ``target`` names
        (a window id or a :meth:`pane_target`).

        Named keys only, each one of :data:`ALLOWED_KEYS`, never literal text,
        and no implicit Enter: what is sent is exactly ``keys``. Raises
        :class:`MultiplexerError` instead of pressing anything when a key is not
        allowed or the target pane is in a mode (copy, clock, ...) that would
        swallow the keys, as :meth:`send_text` does (#949).

        NON-abstract so released out-of-tree backends keep working unchanged:
        the default raises :class:`MultiplexerError` ("cannot send keys"), and
        the caller reads that as a refusal. A backend that can press keys
        overrides this."""
        raise MultiplexerError(f"{type(self).__name__} cannot send named keys to a pane")

    # ----------------------------------------------------- client / attach

    @abstractmethod
    def attach_target_argv(self, target: str) -> list[str]:
        """argv that attaches the caller's terminal to ``target`` (a
        :meth:`target` token — session-only or session+window — or a
        backend-native id)."""

    @abstractmethod
    def current_pane_id(self) -> str | None:
        """Native id of the pane this process runs in, or None when not inside
        the multiplexer."""

    @abstractmethod
    def current_window_id(self) -> str | None:
        """Native id of the window this process runs in, or None when not inside
        the multiplexer. Must match the form :meth:`list_windows` puts in a
        ``window_id`` column — the ctl-window prune skips its own window by
        comparing them."""

    @abstractmethod
    def current_session(self) -> str | None:
        """Name of the session this process runs in, or None when not inside the
        multiplexer."""

    def current_return_target(self) -> str | None:
        """Target an interactive attach records so the parked-window return
        trailer / :meth:`switch_client` can send the client back to the pane
        this process runs in; None when not inside the multiplexer. The value
        is backend-composed and replayed opaquely, so each backend emits
        whatever its own ``switch-client`` resolves best. Default: the native
        pane id — globally unique on a one-server multiplexer (tmux) and the
        pass-through form for native-id backends. A backend whose ids do not
        resolve from another session's context (e.g. psmux, one server per
        session) overrides this to emit a qualified form."""
        return self.current_pane_id() or None

    @abstractmethod
    def detach_client(self) -> bool:
        """Detach the client viewing the current session. Returns True iff a
        client was actually detached — **effect, not dispatch**: a transport
        failure answers False, and so does a backend with no real detach.
        tmux gets this from the exit code (`detach-client` fails with "no
        current client"); a backend whose CLI exits 0 either way measures it
        instead (psmux counts the session's attached clients across the call).
        Callers that only want the terminal handed back may ignore the answer;
        the parked-window return path cannot — it clears its return option on a
        True, and a vacuous one strands the human. It reads a False as
        UNREACHABLE: on tmux that is positive evidence nobody is watching this
        window any more, but off tmux the same False also covers an effect the
        backend could not observe and a backend with no detach verb at all, so
        the response is a policy for the uncertainty rather than proof (see
        tui.launch.return_attached_client)."""

    @abstractmethod
    def switch_client(self, target: str, last_fallback: bool = False) -> bool | None:
        """Switch the current client to ``target`` (optionally falling back to
        the last client on failure). ``target`` is a :meth:`target` token or a
        backend-native id.

        Three answers, because the parked-window return path asks two questions
        of the one verb — did the switch happen, and is anyone still at this
        terminal:

        - ``True`` — a switch happened. Effect, not dispatch, the same rule as
          :meth:`detach_client`.
        - ``False`` — the **joint** claim: no switch happened *and* the client
          is still here. The verb ran, refused, and moved nobody.
          :func:`tui.launch.return_attached_client` reads it as ATTENDED and
          keeps prompting this terminal, so do not answer it for the first half
          alone.
        - ``None`` — cannot vouch for the second half: the verb's answer never
          arrived (a timed-out call), its effect was unobservable, or there was
          no client here to move. That reads as UNREACHABLE — the sweep keeps
          its return option but stops prompting, which is the safe way to be
          wrong, since prompting into a window nobody is viewing blocks a
          ``--repeat`` sweep on ``input()`` forever and the parked trailer's
          retry cannot recover it (it sits behind that same blocking read).

        A backend that never widened to the third state keeps working — a bool
        is a valid answer and the seam only loses a distinction that backend
        never drew. What no backend may do is answer ``False`` for a move it
        merely could not confirm, or a vacuous ``True`` (#659)."""

    @abstractmethod
    def available(self) -> bool:
        """True iff this backend can run on the current host (e.g. its binary is
        on PATH)."""

    def version(self) -> str | None:
        """The backend binary's version string, or None when unavailable. Not
        abstract: backends that can't report one inherit this default. The
        implementation owns the binary invocation so it stays behind the seam.

        **One bounded line.** Consumers render this inline — the `bmad-loop mux`
        table, `validate`'s preflight finding, the diagnostic dump, the
        forced-backend warning — so a binary whose `--version` prints several
        lines (psmux prints a `tmux X.Y.Z` compatibility line plus its own)
        must fold them into one here rather than leave each caller to cope, and
        a very long one line breaks the same surfaces a newline does.
        :func:`fold_version` is the canonical fold, and the inline consumers
        also apply it defensively: an out-of-tree backend can only be asked to
        keep this promise, not made to. The one caller that also *parses* this
        string (the psmux backend's version gate) anchors at its start, so a
        folding backend keeps the identifying version in the first segment."""
        return None

    def version_error(self) -> str | None:
        """Why the most recent :meth:`version` call answered None despite the
        binary being there — a crashing probe, a hung server, an AV-blocked exe.
        None when that call succeeded, when there was no binary to ask, when no
        probe has run yet, or when the backend keeps no such record (the default
        here, so an out-of-tree backend inherits silence rather than breaking).

        This is a *diagnostic*, not a second contract: `version()` keeps its None
        sentinel (observation may degrade) and this only recovers the identity of
        the failure it dropped, which is otherwise indistinguishable from "the
        binary reports no version" (#428). Must not raise.

        It describes the LAST probe, so read it directly after :meth:`version`,
        **on an instance you own** — nothing recomputes it, a later successful
        probe clears it, and the record is unsynchronized per-instance state. The
        process-wide :func:`get_multiplexer` backend is shared across the TUI's
        worker threads, so a caller reading the accessor off THAT instance can be
        handed another thread's probe. :func:`detect_multiplexers` is the one
        in-tree reader and builds its own instance per row."""
        return None

    def registry_root(self) -> str | None:
        """The registry this backend's verbs currently resolve targets through,
        or ``None`` when the backend has no registry namespace at all.

        ``None`` is the default and the tmux answer: tmux addresses a server by
        socket, and there is no root an operator could be pointed at. Backends
        that DO namespace (see :meth:`legacy_registries` for the concept) answer
        the root in force, so a frontend can disclose it — an operator whose own
        client reads a different root sees none of these sessions, and is told
        "no sessions" rather than an error.

        A diagnostic, like :meth:`version_error`: must not raise, and a value it
        cannot use (one the transport would reject) still comes back verbatim
        rather than as ``None`` — "the root is unusable" and "there is no root"
        are different facts and the caller acts on the difference.

        ``None`` from a backend that DOES namespace means "no root in force":
        its verbs then address the transport's own *default* registry, which is
        shared with every project and with the operator. That is a different
        fact from tmux's ``None`` (no namespace exists), and
        :meth:`has_registry_namespace` is how a caller tells them apart."""
        return None

    def has_registry_namespace(self) -> bool:
        """Whether this transport namespaces sessions by registry at all — a
        property of the backend, independent of whether a root is currently in
        force (see :meth:`registry_root` / :meth:`legacy_registries` for the
        concept).

        ``False`` is the default and the tmux answer: one server for the
        machine, and ``registry_root() is None`` means exactly that. A backend
        answering ``True`` here with ``registry_root()`` ``None`` is running on
        its own default registry — shared, not this project's — which is what
        ``runs._registry_proves_ownership`` needs to know before it lets an
        untagged session be claimed on run-directory evidence."""
        return False

    def legacy_registries(self) -> list[TerminalMultiplexer]:
        """Backends addressing *other* registries this one's own sessions may
        still be living in, for the cleanup sweep. ``[]`` by default — a backend
        with a single registry, tmux included, has nothing to sweep.

        **The registry-namespace seam concept.** A *registry* is wherever a
        multiplexer keeps the per-session addressing state its verbs resolve a
        target through: for psmux, the ``PSMUX_DATA_DIR`` directory of
        ``.port``/``.key`` files, one per session. It is a namespace, not a
        filter — a session in registry A is not merely hidden from a verb aimed
        at registry B, it is unaddressable from it. bmad-loop aims psmux at a
        per-project root (``runs.mux_registry_root``), which is what makes this
        method necessary: sessions created before that root existed are in
        psmux's default registry, addressable only by a backend pointed there.

        Each element must be an independent instance bound to its registry, and
        must NOT work by mutating this process's environment: the callers include
        a TUI worker thread running beside other threads issuing ordinary verbs,
        and a global swap would silently aim one of *those* at the wrong
        registry — the same live-session-reads-as-gone failure the per-project
        root exists to prevent.

        A porting note for a new OS or multiplexer: if the transport has no such
        namespace, inherit this default and nothing else changes. If it does,
        the seam wants the derivation in ``runs`` (keyed on the project, never on
        the run or the shell) and the sweep here — see
        ``docs/porting-to-a-new-os.md``."""
        return []

    def inherited_env(
        self,
        session: str,
        name: str,
        *,
        on_fault: Callable[[str], None] | None = None,
    ) -> str | Unset | None:
        """What a new pane in ``session`` will inherit for the environment
        variable ``name``: its value (``""`` included), :data:`UNSET` when it is
        confirmed absent, or ``None`` when this transport cannot tell.

        A multiplexer server is long-lived, and its panes inherit the
        environment the server started with rather than the one of the client
        asking for the pane, so a launcher cannot read the answer off its own
        environment (#731). Must not raise. A query the backend supports but
        could not complete (timeout, missing binary, an unexpected reply)
        answers ``None`` **and** hands ``on_fault`` a one-line description, so a
        caller can tell "tried and failed" from "cannot tell"; with no sink the
        backend says nothing.

        Non-abstract, defaulting to ``None`` with nothing reported, so released
        out-of-tree backends keep working unchanged. tmux and psmux answer it
        through ``show-environment``."""
        return None

    def window_pane_pids(self, target: str) -> list[int]:
        """Best-effort OS pids of ``target``'s pane root processes, for the kill
        escalation. Not abstract: backends that can't (or don't) report pids
        inherit this default. ``[]`` means unknown or capability not offered —
        callers must degrade (skip the pid-level escalation) and never read
        ``[]`` as "no processes". Must not raise."""
        return []


# A version is rendered inline, and `bmad-loop mux` sizes every column off its
# widest cell — so one 300-char version pads the VERSION column to 306 and the
# row past 350, unreadable for the same reason an embedded newline was (#321).
# Length is half the seam's promise, not a separate concern. 80 keeps the widest
# cell inside a standard terminal with room to spare over the real probes, which
# fold to ~42 (`tmux 3.4; psmux 3.3.8 (66cf613 2026-08-18)`).
VERSION_MAX_CHARS = 80


def fold_version(raw: str | None) -> str | None:
    """Collapse a version string onto the one bounded line the
    :meth:`TerminalMultiplexer.version` seam promises. Segments keep their
    order (the psmux version gate anchors a parse at the first) and are
    stripped; a fold over :data:`VERSION_MAX_CHARS` is cut at the tail, which
    that anchored parse never reads; an all-blank value folds to None — the
    seam's "no version" sentinel — never to ``""``. Idempotent, so the seam's
    own fold and each consumer's defensive one compose.

    Line breaks only: a tab or an ANSI escape *inside* a segment survives and
    can still misalign a table. Widening this to collapse all whitespace would
    rewrite well-behaved single-line versions, which the seam promises not to
    touch. And the fold is one-way — ``"; "`` is a plausible substring of a real
    version banner, so a boundary is not recoverable by splitting on it."""
    if not raw:
        return None
    folded = "; ".join(line.strip() for line in raw.splitlines() if line.strip())
    if len(folded) > VERSION_MAX_CHARS:
        folded = folded[: VERSION_MAX_CHARS - 1] + "…"
    return folded or None


# (name, matches(platform) -> bool, factory() -> TerminalMultiplexer)
_BACKENDS: list[tuple[str, Callable[[str], bool], Callable[[], TerminalMultiplexer]]] = []
_BUILTINS_LOADED = False
# The policy [mux] backend choice — (name, origin policy path) — installed once
# per CLI invocation by cli._configure_mux via configure_multiplexer. None = auto.
_CONFIGURED: tuple[str, Path | None] | None = None

# Per-platform default backend name, consulted only when that backend is both
# registered AND available on this host. psmux is a bundled builtin (registered
# below), so on a win32 host it applies whenever psmux reports available; if it
# isn't, selection falls through to the first platform match / fallback.
_PLATFORM_DEFAULTS: dict[str, str] = {"win32": "psmux"}
_DEFAULT_BACKEND = "tmux"  # every platform not listed above


def register_multiplexer(
    name: str,
    matches: Callable[[str], bool],
    factory: Callable[[], TerminalMultiplexer],
) -> None:
    """Register a transport backend. ``matches(sys.platform)`` decides automatic
    selection; ``name`` is the key for the ``BMAD_LOOP_MUX_BACKEND`` override.
    Bundled backends register from :func:`_load_builtin_backends`, seeded here
    rather than only by the resolution entry points, so an out-of-tree package can
    never shadow a bundled name. An out-of-tree backend calls this at import time
    — no core edit required.

    Seeding on *this* side is what makes first-wins an invariant instead of an
    ordering coincidence. ``_BACKENDS`` is an ordered list and every consumer
    takes the first entry under a name (:func:`_factory_by_name` and all three
    :func:`_select` loops), so whichever registration lands first owns the name.
    An external module runs its ``register_multiplexer`` calls as an import side
    effect, and that import is not always triggered by a mux resolution: a
    plugin's ``[python]`` module is exec'd in-process by ``plugins/registry.py``,
    which has no ordering relationship to the first :func:`get_multiplexer` call.
    Arriving first, it would land ahead of the bundled tmux entry and be selected
    in its place. Seeding keeps the bundled entry first; the external stays behind
    it, since this list appends rather than dedups — which is exactly what a
    shadowed name should look like."""
    _load_builtin_backends()
    _BACKENDS.append((name, matches, factory))
    get_multiplexer.cache_clear()  # a later registration must not be shadowed by a cached pick


def _load_builtin_backends() -> None:
    """Register the bundled backends — tmux (POSIX) and psmux (native Windows);
    every other backend is out-of-tree and arrives via
    :func:`_load_external_backends` or a manual import. Idempotent and lazy
    (called from :func:`get_multiplexer` and from :func:`register_multiplexer`,
    not at module import) to stay cycle-safe. Registers inline rather than via
    tmux_backend's import side effect so the registry can be cleared and
    re-loaded deterministically (a re-import is a no-op once cached) —
    mirroring ``process_host._load_builtin_hosts``.

    The flag sits between the imports and the registrations, and both halves of
    that position are load-bearing: below the imports so a transient import
    failure leaves the seeding retryable, above the registrations because they
    re-enter this function through :func:`register_multiplexer`. The adapter twin
    sets it at the very top only because its builtins are lazy thunks with
    nothing to import first."""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    from .psmux_backend import PsmuxMultiplexer
    from .tmux_backend import TmuxMultiplexer

    # Set after the imports but BEFORE the registrations. Below the imports so a
    # transient import failure still retries; above the registrations because they
    # re-enter this function through register_multiplexer, and a flag set
    # afterwards would recurse without end.
    _BUILTINS_LOADED = True
    # tmux is the default everywhere except native Windows (no tmux binary there);
    # get_multiplexer still falls back to tmux when no backend matches. Builtins
    # register before externals, so tmux keeps first-wins on any name collision.
    register_multiplexer("tmux", lambda platform: platform != "win32", TmuxMultiplexer)
    # psmux speaks the tmux CLI through its own distinctly-named binary, so
    # native Windows gets the tmux-family backend with a PowerShell dialect.
    register_multiplexer("psmux", lambda platform: platform == "win32", PsmuxMultiplexer)


# The entry-point group an out-of-tree backend package advertises its module
# under; importing the module runs its register_multiplexer call. Loader state:
# scanned-once flag + per-entry-point failure reasons for mux/validate to show.
MUX_BACKENDS_GROUP = "bmad_loop.mux_backends"
_EXTERNALS_LOADED = False
_EXTERNAL_ERRORS: dict[str, str] = {}


def _load_external_backends() -> None:
    """Import every ``bmad_loop.mux_backends`` entry point; each module
    self-registers via :func:`register_multiplexer` at import time. Called after
    :func:`_load_builtin_backends`, so builtins keep first registration (tmux
    stays first-wins on a name collision) and selection precedence is unchanged.

    A broken third-party distribution must never break backend selection:
    failures are recorded in ``_EXTERNAL_ERRORS`` (surfaced by ``bmad-loop mux``
    and the ``validate`` preflight via :func:`external_backend_errors`), not
    raised. Unlike ``_BUILTINS_LOADED``, the loaded-flag is set up front: a
    third-party import failure is not transient, and retrying on every
    selection would re-import (and re-fail) each time.

    Entry points are visited in (name, distribution) order. ``importlib.metadata``
    yields them in distribution-discovery order, which varies with ``sys.path``, so
    without an explicit sort two hosts carrying the same packages could register a
    collision in a different order — and the order failures are recorded in would
    be a fact about the install rather than about the packages.

    The distribution belongs in the key because the name alone is NOT a total
    order. ``entry_points(group=...)`` does not dedup across distributions, so two
    packages advertising the same entry-point name come back as two entries, and
    ``sorted`` is stable — a name-only key resolves that tie straight back into
    ``sys.path`` order.

    Such a same-named failure now ACCUMULATES rather than overwriting: recording
    goes through :func:`~.entrypoints.record_load_error`, which appends under the
    entry-point name and labels each reason with its distribution."""
    global _EXTERNALS_LOADED
    if _EXTERNALS_LOADED:
        return
    _EXTERNALS_LOADED = True
    try:
        eps = sorted(
            importlib.metadata.entry_points(group=MUX_BACKENDS_GROUP),
            key=lambda e: (e.name, getattr(e.dist, "name", "") or ""),
        )
    except Exception as exc:  # diagnostics path, never crash selection
        _EXTERNAL_ERRORS["<entry-point scan>"] = f"{type(exc).__name__}: {exc}"
        return
    for ep in eps:
        try:
            ep.load()  # module import runs register_multiplexer(...)
        except Exception as exc:  # one bad package must not hide the rest
            record_load_error(_EXTERNAL_ERRORS, ep, exc)


def external_backend_errors() -> dict[str, str]:
    """Entry-point name -> failure reason(s) for every external backend that failed
    to load this process (empty when all loaded). For diagnostics surfaces.

    One value may carry MORE than one reason, ``"; "``-joined: two distributions
    may advertise the same entry-point name, and each of their failures is kept
    (see :func:`~.entrypoints.record_load_error`). Each reason is labelled with
    its distribution whenever one is resolvable."""
    return dict(_EXTERNAL_ERRORS)


def configure_multiplexer(name: str | None, *, origin: Path | None = None) -> None:
    """Install the policy ``[mux] backend`` choice (``None``/``""`` = auto).

    Called once per CLI invocation (``cli.main``, after parsing ``--project``)
    before any :func:`get_multiplexer` consumer runs, so probe/diagnose/attach —
    which never load policy themselves — select under the persisted choice too.
    Idempotent: the selection cache is cleared only when the effective value
    changes, so the process-wide singleton identity survives repeated
    same-value configuration."""
    global _CONFIGURED
    new = (name, origin) if name else None
    if new == _CONFIGURED:
        return
    _CONFIGURED = new
    get_multiplexer.cache_clear()


def _known() -> str:
    return ", ".join(name for name, _, _ in _BACKENDS) or "(none registered)"


def _factory_by_name(name: str) -> Callable[[], TerminalMultiplexer] | None:
    for reg_name, _, factory in _BACKENDS:
        if reg_name == name:  # duplicate registrations: first wins, as in the loop below
            return factory
    return None


def _raised(what: str, exc: BaseException) -> str:
    # One wording for every probe fault this module folds, stderr and row alike.
    return f"{what} raised {type(exc).__name__}: {exc}"


def _probe_available(backend: TerminalMultiplexer) -> tuple[bool, str | None]:
    """``available()`` read through a guard, keeping the fault it folds: the
    verdict, and ``None`` or the raise that forced it to False."""
    try:
        return bool(backend.available()), None
    except Exception as exc:
        return False, _raised("available()", exc)


_PROBE_FAULTS_WARNED: set[tuple[str, str]] = set()


def _usable(backend: TerminalMultiplexer) -> bool:
    """``available()`` read through a guard: selection must never crash on a
    backend's host probe, so a missing or raising probe reads as unavailable.

    That False is a fold, not an answer, so it says so on stderr (DW-464) —
    once per process per distinct fault, like :func:`mux_usable`'s warning:
    the TUI's observers re-probe through here on every poll."""
    usable, fault = _probe_available(backend)
    if fault is not None:
        key = (type(backend).__name__, fault)
        if key not in _PROBE_FAULTS_WARNED:
            _PROBE_FAULTS_WARNED.add(key)
            print(
                f"warning: multiplexer backend {key[0]} {fault}; reading it as unavailable",
                file=sys.stderr,
            )
    return usable


def backend_forced() -> bool:
    """True when selection is pinned by the env var or the policy choice.

    A forced name bypasses ``available()`` throughout (an explicit choice is
    trusted; the backend fails loudly if it can't run), so launch preflights
    that refuse an unusable backend must stand down for it too — via
    :func:`mux_usable`, which stands down loudly."""
    return bool(envvars.mux_backend()) or _CONFIGURED is not None


_FORCED_UNUSABLE_WARNED = False


def mux_usable(backend: TerminalMultiplexer | None = None) -> bool:
    """The one usability gate for launch preflights and TUI observers
    (attach, liveness, prune): the backend probes available, or its selection
    is forced. Every gate must share this rule — if launch trusts a forced
    backend but observers don't, a launched run becomes invisible to the rest
    of the TUI with no error anywhere.

    A forced backend that probes unavailable is still trusted, but says so
    once per process on stderr: a missing binary fails loudly on first use
    anyway, while a version-gated binary works right up until the gated defect
    fires — proceeding must not be silent."""
    global _FORCED_UNUSABLE_WARNED
    if backend is None:
        backend = get_multiplexer()
    if _usable(backend):
        return True
    if not backend_forced():
        return False
    if not _FORCED_UNUSABLE_WARNED:
        _FORCED_UNUSABLE_WARNED = True
        try:
            version = fold_version(backend.version())
        except Exception:  # a broken probe must not break the warning
            version = None
        print(
            f"warning: forced multiplexer backend {type(backend).__name__} reports "
            f"unavailable (version: {version!r}); proceeding because the choice is "
            "pinned — a version-gated backend can misbehave mid-run",
            file=sys.stderr,
        )
    return True


def _select() -> tuple[TerminalMultiplexer, str, str]:
    """Resolve the backend by precedence; returns ``(instance, name, reason)``.

    1. ``env`` — ``BMAD_LOOP_MUX_BACKEND`` forces a backend by name
    2. ``policy`` — the ``[mux] backend`` choice installed by
       :func:`configure_multiplexer`, same forced-by-name semantics
    3. ``platform-default`` — this platform's default, iff registered +
       platform match + available
    4. ``first-match`` — first registered backend matching the platform that is
       available (registration order breaks ties among available backends)
    5. ``fallback`` — the historical behavior, preserved so a POSIX host without
       tmux still returns TmuxMultiplexer and ``validate`` reports it
       unavailable: first platform match regardless of availability, then tmux

    A forced name (1-2) bypasses both the platform predicate and ``available()``
    — an explicit choice is trusted, and the backend itself fails loudly if it
    can't run. A forced name matching nothing is a misconfiguration; never
    silently fall back to tmux (wrong/unsafe on a non-POSIX host)."""
    _load_builtin_backends()
    _load_external_backends()
    forced = envvars.mux_backend()
    if forced:
        factory = _factory_by_name(forced)
        if factory is None:
            raise MultiplexerError(
                f"BMAD_LOOP_MUX_BACKEND={forced!r} matches no registered backend; known: {_known()}"
            )
        return factory(), forced, "env"
    if _CONFIGURED is not None:
        name, origin = _CONFIGURED
        factory = _factory_by_name(name)
        if factory is None:
            where = f"[mux] backend = {name!r}" + (f" in {origin}" if origin else "")
            raise MultiplexerError(f"{where} matches no registered backend; known: {_known()}")
        return factory(), name, "policy"

    # Construct each candidate at most once across the remaining steps.
    instances: dict[str, TerminalMultiplexer] = {}

    def _instance(name: str, factory: Callable[[], TerminalMultiplexer]) -> TerminalMultiplexer:
        if name not in instances:
            instances[name] = factory()
        return instances[name]

    default = _PLATFORM_DEFAULTS.get(sys.platform, _DEFAULT_BACKEND)
    for name, matches, factory in _BACKENDS:
        if name != default:
            continue
        # first registration with the default name wins, as everywhere else;
        # it must also claim this platform — a name-colliding backend for
        # another platform doesn't get defaulted onto this one.
        if matches(sys.platform):
            backend = _instance(name, factory)
            if _usable(backend):
                return backend, name, "platform-default"
        break
    for name, matches, factory in _BACKENDS:
        if matches(sys.platform) and _usable(_instance(name, factory)):
            return instances[name], name, "first-match"
    for name, matches, factory in _BACKENDS:
        if matches(sys.platform):
            return _instance(name, factory), name, "fallback"
    from .tmux_backend import TmuxMultiplexer  # bottom fallback, as before

    return TmuxMultiplexer(), "tmux", "fallback"


@functools.lru_cache(maxsize=1)
def get_multiplexer() -> TerminalMultiplexer:
    """Return the process-wide terminal multiplexer, selected by registry.

    Selection precedence lives in :func:`_select` (env var, policy choice,
    platform default, first available match, historical fallback). Cached —
    tests that flip the env var must call ``get_multiplexer.cache_clear()``;
    :func:`register_multiplexer` and :func:`configure_multiplexer` clear it
    themselves."""
    return _select()[0]


@dataclass(frozen=True)
class MuxBackendInfo:
    """One registered backend's detection row, for ``bmad-loop mux`` and the
    ``validate`` preflight."""

    name: str
    matches_platform: bool
    available: bool
    version: str | None
    selected: bool
    reason: str  # "" unless selected: env | policy | platform-default | first-match | fallback
    # The diagnostic version() dropped, when it answered None with the binary
    # present (TerminalMultiplexer.version_error). Defaulted so it is additive
    # for anyone constructing this row positionally.
    version_error: str | None = None
    # Why ``matches_platform`` or ``available`` reads False when it is a fold,
    # not an answer: the platform predicate, the factory or ``available()``
    # raised (DW-464). ``"; "``-joined when more than one did. Appended with a
    # default for the same reason as version_error.
    probe_error: str | None = None


def detect_multiplexers() -> list[MuxBackendInfo]:
    """Probe every registered backend: availability, version, platform match,
    and which one :func:`_select` would pick (with its reason).

    Every per-backend probe in the row loop is guarded — this feeds diagnostics,
    which must work on a misconfigured host: a forced unknown name yields rows
    with no selected mark, and a backend whose factory or probes blow up there
    reads as unavailable, naming the raise in ``probe_error`` (or, for
    ``version()``, ``version_error``). Two steps ahead of that loop are NOT fully guarded, so
    this function can raise: the registry loads (a broken third-party entry point
    is recorded, not raised — :func:`_load_external_backends` — but a failed
    import of a bundled backend, i.e. a broken install, propagates), and the
    :func:`_select` call, which catches only :class:`MultiplexerError` — a factory
    or platform predicate that raises while selection runs it propagates. Constructs
    every registered backend, so factories must stay cheap, side-effect-free
    constructors (true of the tmux family)."""
    _load_builtin_backends()
    _load_external_backends()
    try:
        _, selected_name, reason = _select()
    except MultiplexerError:
        selected_name, reason = None, ""
    rows: list[MuxBackendInfo] = []
    seen: set[str] = set()
    for name, matches, factory in _BACKENDS:
        if name in seen:  # duplicate registrations: only the selectable (first) one is shown
            continue
        seen.add(name)
        # A raising probe still reads False/None as before, but the row keeps
        # its identity (DW-464) — the #428 blindness version_error fixed for
        # version(), here for the probes that decide the other two columns.
        faults: list[str] = []
        try:
            matches_platform = bool(matches(sys.platform))
        except Exception as exc:
            matches_platform = False
            faults.append(_raised("platform predicate", exc))
        version: str | None = None
        version_error: str | None = None
        try:
            backend = factory()
        except Exception as exc:
            available = False
            faults.append(_raised("factory", exc))
        else:
            # The row carries this fault, so it takes the quiet probe, not
            # _usable's stderr warning.
            available, fault = _probe_available(backend)
            if fault is not None:
                faults.append(fault)
            # version() is cosmetic: its failure must not overwrite the
            # already-computed availability (a selected backend would
            # otherwise show a contradictory available=False row). It is
            # named in version_error, whose question — why is there no
            # version — a raise answers too.
            try:
                version = fold_version(backend.version())
            except Exception as exc:
                version, version_error = None, _raised("version()", exc)
            if version is None and version_error is None:
                # Read only after version(), which is what it describes, and
                # only when there is a None to explain. Guarded like every other
                # probe in this loop — none of them may raise out of it.
                try:
                    version_error = backend.version_error()
                except Exception:
                    version_error = None
        selected = name == selected_name
        rows.append(
            MuxBackendInfo(
                name=name,
                matches_platform=matches_platform,
                available=available,
                version=version,
                selected=selected,
                reason=reason if selected else "",
                version_error=version_error,
                probe_error="; ".join(faults) or None,
            )
        )
    return rows
