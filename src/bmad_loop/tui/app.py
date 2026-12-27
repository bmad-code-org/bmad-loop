"""`bmad-loop tui` application shell.

Observer/launcher only: the TUI never runs engines in-process. Run control
(r/s/e) launches detached bmad-loop processes in the control session via
tui.launch (bmad-loop-ctl, which the launch toasts print). Dry runs are
captured into a text modal; validate renders its `--json` document into a
findings modal (falling back to the text one), so the verdict is the document's `ok` rather than an exit code.
The g binding opens the policy.toml settings editor. The ctrl+p command palette
lists every key-bound command live on the current screen or modal (tui.commands).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import App, SuspendNotSupported, SystemCommand
from textual.binding import Binding
from textual.screen import Screen
from tomlkit.exceptions import ParseError

from .. import (
    bmadconfig,
    decisions,
    deferredwork,
    devcontract,
    frontmatter,
    multirepo,
    policy,
    resolve,
    runs,
    runsetup,
    stories,
    ticketlayout,
    tickets_source,
    ticketstore,
    tickettree,
    verify,
    worksource,
)
from ..adapters.multiplexer import MultiplexerError, get_multiplexer, mux_usable
from ..journal import Journal, load_state, state_lock
from ..model import (
    PAUSE_ENVIRONMENT,
    PAUSE_EPIC_BOUNDARY,
    PAUSE_ESCALATION,
    PAUSE_PLAN_CHECKPOINT,
    PAUSE_SPEC_APPROVAL,
    PAUSE_STORY_CHECKPOINT,
    PAUSE_STORY_GATE,
    PAUSE_TICKET_HITL,
    PAUSE_TICKET_REFINE,
    PAUSE_TICKET_TREE,
    PAUSE_WORKER_DRAIN,
    Phase,
    RunState,
    StoryTask,
    TicketBinding,
    env_fault_site_reverifiable,
)
from ..platform_util import LockUnavailableError, require_root_pinned, resolve_or_lexical
from ..policy import POLICY_FILE
from ..process_host import ProcessHostError
from ..runs import RUNS_DIR, RearmError, StopRunError
from . import commands, data, launch, widgets
from .screens.dashboard import DashboardScreen, load_policy_noting_deprecations
from .screens.modals import (
    ConfirmModal,
    ConfirmResumeModal,
    DecisionModal,
    EscalationModal,
    PauseReasonModal,
    ReverifyModal,
    SpecReviewModal,
    StartRunModal,
    StartSweepModal,
    StoryCheckpointModal,
    TextOutputModal,
    ValidateFindingsModal,
)
from .screens.settings_screen import SettingsScreen
from .settings import PolicyDoc


def _engine_possibly_live(run_dir: Path) -> bool:
    live = data.liveness(run_dir)
    if live == "alive":  # provably live, pid-backed or via a legacy session
        return True
    # 'unknown' means possibly-live only for a pid-backed run (a win32 engine
    # whose pid exists but is unreadable). A legacy pid-less run's 'unknown' just
    # means no session was found — it must not flag every old finished run.
    return live == "unknown" and runs.read_pid(run_dir) is not None


def _replan_ticket_tree(
    project_root: Path, pinned_initiative: str | None, *, folder: Path | None = None
) -> tickettree.TicketTreeLike:
    """The tree a tickets-mode "Request replan" marks the plan through: the installed
    ``tickets.py`` under ``project_root`` (the plan's live root), pinned to the run's
    initiative, through a parent's child ``folder`` when given. Tests replace it
    with a ``FakeTicketTree``."""
    return tickettree.TicketTree(
        multirepo.documents_root(project_root), pinned_initiative=pinned_initiative, folder=folder
    )


# Textual has no unlimited toast lifetime (`timeout=None` is the 5s default), and
# Windows' timer sleep cannot take `inf`, so "until clicked" is a day.
_PERSISTENT_TOAST_S = 24 * 60 * 60.0

# Pause stages whose payload is the pause reason, never a spec: the viewer is
# `PauseReasonModal`. The three ticket stages are raised at pick time, before the
# ticket is recorded in state.tasks, or (ticket-tree) about the tree itself; a
# worker drain's reason lists each blocking worker run and its remedy.
_SPECLESS_STAGES = (
    PAUSE_STORY_GATE,
    PAUSE_ENVIRONMENT,
    PAUSE_TICKET_HITL,
    PAUSE_TICKET_REFINE,
    PAUSE_TICKET_TREE,
    PAUSE_WORKER_DRAIN,
)


def _deferred_units(state: RunState) -> list[str]:
    """DEFERRED worktree units other than the paused story, in `state.tasks`
    order (DW-524). A unit is a task with a mounted `worktree_path`; the CLI's
    `resolve --reverify --story <key>` accepts one under any pause, so these are
    the targets nothing else in the TUI points at. No refusal logic: what the CLI
    refuses (sweep runs, a missing dev result, …) it refuses in its own window."""
    return [
        key
        for key, task in state.tasks.items()
        if key != state.paused_story_key and task.phase == Phase.DEFERRED and task.worktree_path
    ]


def _reverify_targets(state: RunState) -> list[str]:
    """Every story `resolve --reverify` could be pointed at from the TUI: the
    paused story first when it is DEFERRED, or ESCALATED at an environment-fault
    site a replay can clear (`model.env_fault_site_reverifiable`, the test
    `runs.reverify_refusal` applies — DW-532), then `_deferred_units`. Only the
    PAUSED escalated story qualifies: it launches without `--story`, so the CLI
    keeps its in-place rule. Any other escalation is never a target — its remedy
    is the resolve agent (`R`), which stays available for this one too."""
    key = state.paused_story_key
    task = state.tasks.get(key) if key else None
    head = (
        [key]
        if key
        and task is not None
        and (
            task.phase == Phase.DEFERRED
            or (task.phase == Phase.ESCALATED and env_fault_site_reverifiable(task))
        )
        else []
    )
    return head + _deferred_units(state)


def _units_pointer(state: RunState) -> str:
    """The `V` pointer for deferred worktree units, or "" when there are none."""
    units = _deferred_units(state)
    if not units:
        return ""
    noun = "unit" if len(units) == 1 else "units"
    return f"deferred worktree {noun} {', '.join(units)}: press V to re-verify kept work"


_T = TypeVar("_T")


class BmadLoopApp(App[None]):
    TITLE = "bmad-loop"

    CSS = """
    #left {
        width: 34;
        /* the divider to #detail is the draggable #split-main bar, not a border */
    }
    #runs {
        height: 2fr;
        min-height: 4;
        border-top: solid $primary-darken-2;
    }
    #runs {
        border-title-color: $text;
        border-title-style: bold;
    }
    #sprint-tree, #stories-table, #tickets-table {
        /* the dividers above these panes are the draggable splitter bars, which
           also carry the section title that used to ride the border-top */
        height: 3fr;
        min-height: 4;
    }
    #deferred {
        height: 2fr;
        min-height: 4;
        /* strip OptionList's default tall border + padding so the pane sits
           flush with the splitter bar above it */
        border: none;
        padding: 0;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #detail {
        width: 1fr;
    }
    #runheader {
        height: auto;
        padding: 0 1;
        background: $boost;
        border-bottom: solid $primary-darken-2;
    }
    #tasks {
        height: auto;
        max-height: 35%;
    }
    #tabs {
        height: 1fr;
    }
    #journal {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("r", "start_run", "run"),
        Binding("s", "start_sweep", "sweep"),
        Binding("e", "resume_run", "resume"),
        Binding("p", "review_pause", "review"),
        Binding("R", "resolve_run", "resolve"),
        Binding("V", "reverify_run", "re-verify"),
        Binding("d", "answer_decisions", "decisions"),
        Binding("a", "attach", "attach"),
        Binding("x", "stop_run", "stop"),
        Binding("S", "graceful_stop_run", "soft-stop"),
        Binding("D", "delete_run", "delete"),
        Binding("A", "archive_run", "archive"),
        Binding("c", "cleanup_sessions", "cleanup"),
        Binding("v", "validate", "validate"),
        Binding("g", "settings", "settings"),
        Binding("M", "toggle_dark", "mode"),
    ]

    def __init__(self, project: Path):
        super().__init__()
        self.project = resolve_or_lexical(project)
        self.sub_title = str(self.project)
        self._dashboard = DashboardScreen(self.project)
        self._policy_deprecations_shown: set[str] = set()

    def on_mount(self) -> None:
        self.push_screen(self._dashboard)
        self.note_policy_deprecations(self._dashboard.policy_deprecations)

    def _load_policy(self) -> policy.Policy:
        """``policy.load`` of the project's policy.toml for an in-session read on
        the message loop, toasting any deprecation notice it raises that this
        session has not shown (DW-603). Raises exactly what ``policy.load`` does."""
        pol, deprecations = load_policy_noting_deprecations(self.project / POLICY_FILE)
        self.note_policy_deprecations(deprecations)
        return pol

    def note_policy_deprecations(self, messages: Iterable[str]) -> None:
        """Toast each policy.toml deprecation notice this app session has not shown
        yet, with the advice text the CLI prints (DW-603). The toast stays up until
        clicked: the fix is an edit the operator has to go and make."""
        for message in messages:
            if message in self._policy_deprecations_shown:
                continue
            self._policy_deprecations_shown.add(message)
            self.notify(
                message,
                title="policy.toml",
                severity="warning",
                timeout=_PERSISTENT_TOAST_S,
                markup=False,
            )

    def action_toggle_dark(self) -> None:
        self.theme = "textual-light" if self.theme == "textual-dark" else "textual-dark"

    def get_system_commands(self, screen: Screen) -> Iterable[SystemCommand]:
        yield from super().get_system_commands(screen)
        yield from commands.palette_commands(screen, self.run_action)

    # ------------------------------------------------------------ run control

    def _mux_missing(self) -> bool:
        if launch.mux_available():
            return False
        self.notify("multiplexer backend unavailable — launch/attach disabled", severity="error")
        return True

    def _mux_guarded(self, probe: Callable[[], _T]) -> tuple[bool, _T | None]:
        """Run a raiser-side multiplexer *read* probe from a foreground action
        handler, converting a transport failure into an error toast. Returns
        (ok, value); when ok is False a MultiplexerError was caught and toasted
        and the handler must abort — a backend hiccup after the availability
        pre-gate fails the action soft instead of crashing the TUI. Foreground
        only: worker threads marshal notify() via call_from_thread (see
        _cleanup_sessions_worker), and launch-layer failures convert to
        LaunchError (see launch._ensure_ctl_session)."""
        try:
            return True, probe()
        except MultiplexerError as e:
            self.notify(str(e), severity="error")
            return False, None

    def _guarded(self, go: Callable[[], None]) -> None:
        """Pre-launch guard mirroring the CLI: the git support floor refused first,
        then the #414 isolation/repo_root conflict (a project outside `repo_root`
        under worktree isolation), then a clean code root (`repo_root`) required,
        plus a confirm when another engine is already live."""
        # First, in `cmd_run`'s own order, and for the reason that order exists: this
        # is a fact about the HOST, so every other answer here would be advice about
        # the wrong thing. Without it the operator got the generic "launch may have
        # failed — attach to control session" toast the dashboard raises 10s later,
        # which names neither git nor the floor and points at a pane to go read.
        #
        # `timeout_s` because this runs on the event loop — the same reason the
        # commit-subject probe below carries one (`_commit_subject`) — and
        # that bound is exactly why a `GitError` here FALLS THROUGH to launch instead
        # of refusing: 5s is not the deadline the detached CLI applies, so a merely
        # slow git would otherwise be refused by a toast on a host the CLI would run
        # on. The guard never authorizes anything — `_reject_under_floor_git` fails
        # closed on that same fault a moment later, in the process that matters —
        # so declining to PRE-EMPT a refusal costs nothing but a slower message.
        # Same disposition, same reasoning, as the unreadable-policy fall-through
        # below: the guard cannot tell "fine" from "could not look".
        try:
            found = verify.git_below_floor(self.project, timeout_s=5)
        except verify.GitError:
            found = None
        if found is not None:
            self.notify(verify.under_floor_git_message(found), severity="error")
            return
        # The detached CLI refuses this combination too, and it is the authority —
        # this only turns a pane that dies immediately into a toast. Ordered ahead of
        # the clean-tree gate for the same reason `cmd_run` orders it ahead: this one
        # says the configuration cannot run at all, so answering "commit or stash
        # first" would send the operator to fix something that is not the problem.
        #
        # An unreadable config or policy falls through to launch rather than
        # blocking: the guard cannot tell "no conflict" from "could not look", so it
        # defers to the CLI, which reads the same two files and fails loudly on
        # whichever one it cannot parse. Both loaders convert an undecodable file
        # into their own typed error, so the two named here are the whole surface;
        # a raw `UnicodeDecodeError` would be a ValueError and escape.
        try:
            loaded = bmadconfig.load_paths(self.project)
        except (bmadconfig.BmadConfigError, OSError):
            loaded = None
        try:
            conflict = None
            if loaded is not None:
                pol = self._load_policy()
                conflict = bmadconfig.worktree_isolation_conflict(loaded, pol.unit_isolation)
                if conflict is None:
                    # the ticket-store topology `cmd_run` refuses next (tickets mode)
                    conflict = ticketstore.store_conflict(
                        self.project, pol.stories.source, pol.unit_isolation
                    )
        except (policy.PolicyError, OSError):
            conflict = None
        if conflict is not None:
            self.notify(conflict, severity="error")
            return
        # The clean-tree gate probes the CODE root, as `cmd_run`/`cmd_sweep` do
        # (`verify.worktree_clean(paths.repo_root, ...)`), so a `repo_root:` override
        # whose checkout is dirty outside the project is refused here as it is there
        # (DW-379). An unreadable config falls through to probing the project, for the
        # fall-through reason above: the detached CLI re-reads the same file and fails
        # loudly on it.
        clean_root = loaded.repo_root if loaded is not None else self.project
        try:
            if not verify.worktree_clean(
                clean_root, project=loaded.project if loaded is not None else None
            ):
                self.notify(
                    "git worktree is not clean — commit or stash first",
                    severity="error",
                )
                return
        except verify.GitError as e:
            self.notify(f"git check failed: {e}", severity="error")
            return
        infos, listing_fault = data.discover_runs(self.project)
        live = [r.run_id for r in infos if _engine_possibly_live(r.run_dir)]
        if live or listing_fault is not None:
            # DW-468: a run the listing could not read may be live too, so an
            # incomplete listing asks rather than reading as "none live".
            # Escaped: the modal body is markup, and a path in the fault is not.
            unread = f"run listing incomplete: {escape(listing_fault)}\n" if listing_fault else ""
            self.push_screen(
                ConfirmModal(
                    "another run may be live",
                    f"live or unknown: {', '.join(live) or 'none readable'}\n{unread}"
                    "launching another engine on the same project may conflict.",
                    confirm_label="launch anyway",
                ),
                lambda ok: go() if ok else None,
            )
        else:
            go()

    def action_start_run(self) -> None:
        if self._mux_missing():
            return
        source, spec_folder = self._stories_defaults()
        self.push_screen(
            StartRunModal(self.project, default_source=source, default_spec_folder=spec_folder),
            self._start_run_result,
        )

    def _stories_defaults(self) -> tuple[str, str]:
        """The [stories] policy source + spec_folder to prefill the start-run
        modal, or the sprint-mode default when policy is unreadable — including
        undecodable, which `policy.load` reports as a `PolicyError` rather than
        letting a raw `UnicodeDecodeError` past this handler.

        `ParseError` is not in the tuple: `policy.load` parses with `tomllib`, so
        the tomlkit error can only arrive from the `PolicyDoc` path in
        :meth:`action_settings`, which catches it there."""
        try:
            pol = self._load_policy()
        except (policy.PolicyError, OSError):
            return worksource.SOURCE_SPRINT, ""
        return pol.stories.source, pol.stories.spec_folder

    def _start_run_result(self, result: dict | None) -> None:
        if not result:
            return
        has_spec_folder = worksource.traits_for(result["source"]).has_spec_folder
        spec_folder = result["spec_folder"] if has_spec_folder else ""
        if has_spec_folder and not spec_folder:
            self.notify("stories mode needs a spec folder", severity="error")
            return
        # `run` takes tickets mode from policy alone (no flag selects it, as
        # `--spec` selects stories), so a pick that disagrees with `[stories]
        # source` would launch the other mode — unless it is stories, whose
        # `--spec` overrides a tickets policy.
        tickets = worksource.SOURCE_TICKETS
        policy_tickets = self._stories_defaults()[0] == tickets
        if (result["source"] == tickets) != policy_tickets and not (
            policy_tickets and has_spec_folder
        ):
            self.notify(
                'tickets mode is chosen in policy: set [stories] source = "tickets" in '
                ".bmad-loop/policy.toml to run it, or another source to leave it",
                severity="error",
            )
            return
        if result["dry_run"]:
            tail = ["run", "--project", str(self.project), "--dry-run"]
            if has_spec_folder:
                tail += ["--spec", spec_folder]
            if result["epic"] is not None:
                tail += ["--epic", str(result["epic"])]
            if result["story"]:
                tail += ["--story", result["story"]]
            if result["max_stories"] is not None:
                tail += ["--max-stories", str(result["max_stories"])]
            self._show_captured("run --dry-run", tail)
            return

        def go() -> None:
            run_id = runs.new_run_id()
            try:
                win_id = launch.start_run_detached(
                    self.project,
                    run_id,
                    spec=spec_folder or None,
                    epic=result["epic"],
                    story=result["story"],
                    max_stories=result["max_stories"],
                )
            except launch.LaunchError as e:
                self.notify(str(e), severity="error")
                return
            if not win_id:
                self._warn_unreachable_launch("run", run_id)
            self.notify(
                f"run {run_id} launched (control session {launch.ctl_session(self.project)})"
            )
            self._dashboard.expect_run(run_id)

        self._guarded(go)

    def _warn_unreachable_launch(self, kind: str, run_id: str) -> None:
        """The launch is running, but its ctl window could not be confirmed
        reachable by the lookup `a`/`x` use — its best-effort tag write did not
        land (#750), its id was not captured, or the listing could not be read.
        Say so beside the success toast instead of letting it imply the
        targeting is sound."""
        self.notify(
            f"{kind} {run_id} launched, but its control window could not be confirmed "
            "as this project's — attach/stop may not reach it; check "
            f"{launch.ctl_session(self.project)} and close it by hand when done",
            severity="warning",
            timeout=15,
        )

    def action_start_sweep(self) -> None:
        if self._mux_missing():
            return
        self.push_screen(StartSweepModal(), self._start_sweep_result)

    def _start_sweep_result(self, result: dict | None) -> None:
        if not result:
            return
        if result["dry_run"]:
            self._show_captured(
                "sweep --dry-run",
                ["sweep", "--project", str(self.project), "--dry-run"],
            )
            return

        def go() -> None:
            run_id = runs.new_run_id()
            try:
                win_id = launch.start_sweep_detached(
                    self.project,
                    run_id,
                    no_prompt=result["no_prompt"],
                    decisions_only=result["decisions_only"],
                    max_bundles=result["max_bundles"],
                )
            except launch.LaunchError as e:
                self.notify(str(e), severity="error")
                return
            if not win_id:
                self._warn_unreachable_launch("sweep", run_id)
            self.notify(
                f"sweep {run_id} launched (control session {launch.ctl_session(self.project)})"
            )
            self._dashboard.expect_run(run_id)

        self._guarded(go)

    def action_answer_decisions(self) -> None:
        """Walk the deferred-work decisions past sweeps left unanswered, one
        modal at a time. Each answer is recorded so the next sweep acts on it
        (build -> bundle, close -> closed, keep-open -> recorded) without asking
        again. No tmux/engine needed — this only edits the ledger and store."""
        missed = data.pending_missed_decisions(self.project)
        if missed.fault is not None:
            # DW-473: nothing could be read, which is not "nothing is pending".
            self.notify(
                f"could not read past sweeps' decisions: {missed.fault}",
                severity="error",
                markup=False,
            )
            return
        if not missed.items:
            self.notify("no unanswered decisions from past sweeps")
            return
        self._walk_decisions(list(missed.items), 0, 0, missed.ledger)

    def _walk_decisions(
        self, pending: list, idx: int, answered: int, ledger: Path | None = None
    ) -> None:
        if idx >= len(pending):
            if answered:
                self.notify(f"recorded {answered} decision(s) — run a sweep to act on any builds")
                self._dashboard._tick(force_rescan=True)
            return
        decision = pending[idx]

        def on_choice(option: object | None) -> None:
            if option is None:  # skipped this one: stop, keep the rest pending
                if answered:
                    self.notify(f"recorded {answered} decision(s)")
                    self._dashboard._tick(force_rescan=True)
                return
            ok = self._record_decision(decision, option, ledger)
            self._walk_decisions(pending, idx + 1, answered + (1 if ok else 0), ledger)

        self.push_screen(DecisionModal(decision), on_choice)

    def _record_decision(
        self, decision: object, option: object, ledger: Path | None = None
    ) -> bool:
        """Record one answered decision, answering whether `_walk_decisions` may
        count it into `recorded N decision(s)`.

        False means either a caught fault (which may follow a partial write) or
        a ledger non-write. The toasts distinguish these by wording and severity;
        the caller excludes both from its count and continues the walk.

        An UNPUBLISHED operand is a third, orthogonal thing and does not touch the
        boolean, in either of its lanes: a publish REFUSED before git ran
        (DW-209/213), and a publish that reached git and FAILED (DW-225/226 — an
        operand in no repository, a gitignored path). The operand list
        `apply_pre_answer` commits is already gated on what that call wrote, so
        either one means an answer that really landed on disk is missing from git
        history — news worth a `warning` toast, but not a reason to stop counting
        the answer as answered. Both arrive as the one `publish_note()` string,
        which rides on the non-write toast where there is one and raises its own
        otherwise.
        """
        # decision/option cross the widget boundary as `object`; their runtime types
        # are the Decision/DecisionOption that apply_pre_answer and `.id` expect.
        try:
            result = decisions.apply_pre_answer(
                self.project,
                decision,  # pyright: ignore[reportArgumentType]
                option,  # pyright: ignore[reportArgumentType]
                date=time.strftime("%Y-%m-%d"),
                listed_ledger=ledger,
            )
        except (
            OSError,
            bmadconfig.BmadConfigError,
            ValueError,
            runs.StateRootError,
            deferredwork.LedgerReadError,
        ) as e:
            # ValueError is the ledger writers' date precondition; it cannot fire
            # from the strftime above. LedgerReadError is the one that IS reachable
            # from the ledger read itself (DW-146): the modal blocks on the human,
            # so a ledger that goes undecodable while it is open raises out of
            # `record_decision`'s locked `read_for_write`. That fault used to arrive
            # as a `ValueError` (a `UnicodeDecodeError` is one) and was caught here;
            # retyping it to a plain `Exception` — deliberately, so no `except
            # OSError` can swallow it — dropped it out of this tuple, and naming it
            # puts it back. StateRootError is reachable too: the ledger
            # write now takes a cross-process lock whose sidecar lives under the
            # state root (#286/#469), and an environment that names no usable root
            # raises it — it is NOT an OSError, so the tuple has to say so.
            # OSError covers the acquisition itself failing against a live holder.
            # Every one of them uncaught here escapes into the Textual event loop
            # and takes the dashboard down mid-walk — the per-decision
            # notification is the right degradation for a modal the human is still
            # stepping through, and the walk continues to the next decision.
            self.notify(
                f"failed to record {decision.id}: {e}",  # pyright: ignore[reportAttributeAccessIssue]
                severity="error",
            )
            return False
        note = result.publish_note()
        if not result.recorded:
            # Report the persistence contract from apply_pre_answer, excluding
            # the non-write from the walk's count. Path resolution can itself fail,
            # so this toast does not distinguish missing files from retired ids.
            saved = (
                ""
                if option.effect == "close"  # pyright: ignore[reportAttributeAccessIssue]
                else "; your answer was saved to the pre-answer store"
            )
            unpublished = "" if note is None else f"; {note}"
            self.notify(
                f"{decision.id}: no decision line was written to the ledger{saved}{unpublished}",  # pyright: ignore[reportAttributeAccessIssue]
                severity="warning",
                markup=False,
            )
            return False
        if note is not None:
            # An otherwise-successful record whose written operand went
            # unpublished. Its own toast, and the answer still counts.
            self.notify(
                f"{decision.id}: {note}",  # pyright: ignore[reportAttributeAccessIssue]
                severity="warning",
                markup=False,
            )
        return True

    def action_resume_run(self) -> None:
        if self._mux_missing():
            return
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return
        run_dir = self.project / RUNS_DIR / run_id
        try:
            state = load_state(run_dir)
        except (OSError, KeyError, ValueError):
            self.notify(f"state for run {run_id} is unreadable", severity="error")
            return
        if state.finished:
            self.notify(f"run {run_id} already finished", severity="warning")
            return
        engine_alive = _engine_possibly_live(run_dir)

        def done(ok: bool | None) -> None:
            # Re-check liveness at confirm time via the shared guard — the modal's
            # warning is display-only and sampled at open time, so route through
            # _do_resume (like the e/viewer and re-arm paths) rather than launching
            # blind; a newly-live engine is caught even if the user confirmed.
            if ok:
                self._do_resume(run_id)

        self.push_screen(ConfirmResumeModal(run_id, state, engine_alive), done)

    def action_attach(self) -> None:
        if self._mux_missing():
            return
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return
        session = runs.session_name(run_id)
        # A ctl listing that failed raises rather than reading as "no window"
        # (#750). Say so, but do not abort: the agent session may still be
        # reachable, so carry on exactly as if there were no ctl window.
        ctl_fault: str | None = None
        try:
            win_id, unproven = launch.ctl_window_lookup(self.project, run_id)
        except MultiplexerError as e:
            win_id, unproven, ctl_fault = None, 0, str(e)
            self.notify(
                f"could not check the run's control window: {e}",
                severity="warning",
                timeout=15,
            )
        ok, agent_live = self._mux_guarded(lambda: launch.agent_session_exists(session))
        if not ok:
            return
        # A parallel coordinator (#229) whose Log pane follows one of its workers
        # (a picked task row, a parked worker, or the first live agent): attach to
        # that worker run's own session, whether or not the parent's own session
        # is open, so `a` lands where the Log and `Y`/`N` point. A dead worker
        # session leaves everything keyed to the parent.
        agent_run = run_id
        if (
            self._dashboard.decision_pending is None
            and (worker := self._dashboard.followed_worker_run_id) is not None
        ):
            worker_session = runs.session_name(worker)
            ok, worker_live = self._mux_guarded(lambda: launch.agent_session_exists(worker_session))
            if not ok:
                return
            if worker_live:
                agent_run, session, agent_live = worker, worker_session, True
        # A sweep blocked on a decision prompt has no agent session — the
        # human answers in the orchestrator's ctl window. Otherwise prefer the
        # live agent session, falling back to the ctl window between sessions.
        wants_ctl = self._dashboard.decision_pending is not None or not agent_live
        if unproven:
            # A window under this run's name was refused because its tag could
            # not be read as ours (#750) — possibly the live orchestrator, even
            # beside a tagged window answered here. Say so whatever is attached.
            lead = (
                "cannot attach to the run window"
                if win_id is None and wants_ctl
                else "attaching without a window it could not prove"
            )
            self.notify(
                f"{lead}: {launch.unproven_ctl_window_notice(self.project, run_id, unproven)}",
                severity="warning",
                timeout=15,
            )
        if win_id is not None and wants_ctl:
            launch.select_ctl_window_id(win_id)
            self._attach_to_target(launch.ctl_target(self.project), return_window=win_id)
            return
        if agent_live:
            # Task windows open detached (DW-635), so the session's current
            # window is the shell; select the agent's before attaching. A
            # failed select is toasted and the attach goes ahead regardless.
            try:
                launch.select_agent_window(self.project, agent_run)
            except MultiplexerError as e:
                self.notify(
                    f"could not select the run's task window, attaching anyway: {e}",
                    severity="warning",
                    timeout=15,
                )
            target = runs.session_target(agent_run)
        else:
            # Textual captures stderr, so agent_session_exists' warning about a
            # same-named session of another project's never reaches the screen.
            # Checked BEFORE the ctl early returns below: the ctl warning says why
            # the window is out of reach, and only this says why the agent
            # session is too.
            ok, refusal = self._mux_guarded(lambda: runs.foreign_session_refusal(session))
            if not ok:
                return
            if refusal is not None:
                # markup=False: the refusal carries a registry path.
                self.notify(
                    f"not attaching: {refusal}", severity="warning", timeout=10, markup=False
                )
                return
            if unproven:
                return  # the warning above already said why
            if ctl_fault is not None:
                return  # "no ctl window" would be a claim the fault toast unsays
            self.notify(
                f"nothing to attach: no live agent session ({session}) and no "
                f"{launch.ctl_session(self.project)} window for this run (runs started outside "
                "the TUI have none)",
                severity="warning",
                timeout=10,
            )
            return
        self._attach_to_target(target)

    def _attach_to_target(self, target: str, return_window: str | None = None) -> None:
        ok, argv = self._mux_guarded(lambda: runs.attach_target_argv(target))
        if not ok:
            return
        # argv is None only when `ok` is False (they are a pair); past this guard it
        # is a real argv, but pyright can't correlate the two — hence the
        # reportArgumentType ignores on the subprocess.call/shlex.join uses below.
        # Backend-honest inside-the-multiplexer probe (current_return_target()
        # is None outside): inside, attach_target_argv returned the
        # fire-and-forget switch/focus form, so no suspend is needed.
        ret = launch.current_return_target()
        if ret is not None:
            # Record our own pane target (session-qualified when resolvable)
            # on the ctl window so its trailing shell switches the client back
            # here when it exits, instead of stranding the user in the control
            # session.
            if return_window is not None:
                launch.set_return_pane(return_window, ret)
            subprocess.call(argv)  # pyright: ignore[reportArgumentType]
            return
        # Outside tmux we attach a throwaway client (under suspend). The ctl
        # session keeps its own shell window, so a closed run window would leave
        # that client parked on the shell rather than ending the attach; tell the
        # window to detach the client on exit so `tmux attach` returns and the
        # TUI resumes where the user left it.
        if return_window is not None:
            launch.set_return_pane(return_window, launch.RETURN_DETACH)
        try:
            with self.suspend():
                subprocess.call(argv)  # pyright: ignore[reportArgumentType]
        except SuspendNotSupported:
            self.notify(
                f"cannot suspend here — run manually: {shlex.join(argv)}",  # pyright: ignore[reportArgumentType]
                severity="warning",
                timeout=10,
            )

    def action_resolve_run(self) -> None:
        if self._mux_missing():
            return
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return
        run_dir = self.project / RUNS_DIR / run_id
        try:
            state = load_state(run_dir)
        except (OSError, KeyError, ValueError):
            self.notify(f"state for run {run_id} is unreadable", severity="error")
            return
        # DW-524: a deferred worktree unit under ANOTHER story's pause is reached
        # by `V`, never by this verb — the pause refusals and the confirm name it.
        pointer = _units_pointer(state)
        if state.paused_stage == PAUSE_ENVIRONMENT:
            # DW-523: nothing ran and nothing was charged — resume lifts it.
            self.notify(
                "an environment pause needs no resolve: fix the environment, then "
                f"resume (`bmad-loop resume {run_id}`)" + (f"\n{pointer}" if pointer else ""),
                severity="warning",
                markup=False,
            )
            return
        # A tickets epic boundary is answered by closing the epic with
        # bmad-agent-po, as a plain `bmad-loop resolve` does: classified ahead of the
        # escalation rule, which refuses it. Every other pause takes the paths below.
        target = tickets_source.epic_close_target(state)
        if isinstance(target, tickets_source.EpicCloseTarget):
            self._confirm_epic_close(run_id, run_dir, target, pointer)
            return
        if target.code != tickets_source.EPIC_CLOSE_NOT_APPLICABLE:
            self.notify(
                target.step + (f"\n{pointer}" if pointer else ""),
                severity="warning",
                markup=False,
            )
            return
        # Admission is `runs.escalation_resolvable`, the CLI's own rule: paused at
        # the escalation stage, or not paused while a story is still escalated —
        # a resume clears the pause before its engine starts (#958).
        if not runs.escalation_resolvable(state):
            self.notify(
                "resolve is only available for a run paused at an escalation"
                + (f"\n{pointer}" if pointer else ""),
                severity="warning",
                markup=False,
            )
            return
        if self._deferred_pause_reverify(run_id, run_dir, state):
            return
        if _engine_possibly_live(run_dir):
            self.notify(f"run {run_id} may still be live — stop it first", severity="warning")
            return
        story = runs.default_escalation_key(state) or "?"

        self.push_screen(
            ConfirmModal(
                "resolve escalation",
                f"open the resolve agent for {story}?\n"
                "converse to fix the frozen spec, then confirm re-arm + resume in that window."
                + (f"\n{pointer}" if pointer else ""),
                confirm_label="resolve",
            ),
            lambda ok: self._launch_resolve(run_id) if ok else None,
        )

    def _confirm_epic_close(
        self,
        run_id: str,
        run_dir: Path,
        target: tickets_source.EpicCloseTarget,
        pointer: str = "",
    ) -> None:
        """Confirm and launch the epic-close resolve for `R`: the CLI opens
        bmad-agent-po in a ctl window, then verifies the epic, confirms and resumes
        there. Liveness is gated before the confirm, as the escalation arm is."""
        if _engine_possibly_live(run_dir):
            self.notify(f"run {run_id} may still be live — stop it first", severity="warning")
            return
        body = (
            f"open bmad-agent-po for epic {target.slug}?\n"
            "close and commit it there; the run resumes in that window."
        )
        if target.rejected:
            body += "\nThe run stays held until this epic is closed."
        self.push_screen(
            ConfirmModal(
                "close epic",
                body + (f"\n{pointer}" if pointer else ""),
                confirm_label="close epic",
            ),
            lambda ok: self._launch_resolve(run_id) if ok else None,
        )

    def action_reverify_run(self) -> None:
        """`V`: re-verify a story's kept work (DW-524) — the paused story when it
        is DEFERRED or ESCALATED at a replayable environment-fault site (DW-532),
        or a DEFERRED worktree unit under any pause. The TUI
        only picks the target and launches `bmad-loop resolve --reverify`; the CLI
        states the claim, confirms, re-checks liveness under the run lock and
        refuses what it refuses, all in the control window."""
        if self._mux_missing():
            return
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return
        run_dir = self.project / RUNS_DIR / run_id
        try:
            state = load_state(run_dir)
        except (OSError, KeyError, ValueError):
            self.notify(f"state for run {run_id} is unreadable", severity="error")
            return
        if not state.paused:
            self.notify("run is not paused — nothing to re-verify", severity="warning")
            return
        targets = _reverify_targets(state)
        if not targets:
            self.notify(f"no story to re-verify in run {run_id}", severity="warning")
            return
        self._open_reverify(run_id, run_dir, state, targets)

    def _open_reverify(
        self, run_id: str, run_dir: Path, state: RunState, targets: list[str]
    ) -> None:
        """Push the target picker; on a chosen key gate on the multiplexer and on
        liveness (at confirm time, like the escalation viewer's Resolve verb) and
        launch. `--story` is passed for every target except the paused story, so
        the CLI's own default keeps its in-place pause rule."""
        paused_key = state.paused_story_key

        def done(key: str | None) -> None:
            if key is None:
                return
            if self._mux_missing() or self._resolve_blocked_by_liveness(run_id, run_dir):
                return
            self._launch_resolve(run_id, reverify=True, story=None if key == paused_key else key)

        self.push_screen(ReverifyModal(run_id, targets, paused_key), done)

    def _deferred_pause_reverify(self, run_id: str, run_dir: Path, state: RunState) -> bool:
        """Take over `R`/`p` on a pause whose story is DEFERRED (DW-522/524).

        A deferred story pauses at the escalation stage (manual recovery), but
        there is no escalation to resolve: the resolve agent and the re-arm would
        both re-drive it from scratch. Its kept work is re-verified by
        `bmad-loop resolve --reverify`, so this opens the re-verify picker
        instead. Returns True when it took over."""
        story_key = state.paused_story_key
        task = state.tasks.get(story_key) if story_key else None
        if task is None or task.phase != Phase.DEFERRED:
            return False
        self._open_reverify(run_id, run_dir, state, _reverify_targets(state))
        return True

    def _launch_resolve(
        self, run_id: str, *, reverify: bool = False, story: str | None = None
    ) -> None:
        """Open the interactive resolve agent for run_id in a ctl window and
        attach — the same path `bmad-loop resolve` drives. The caller has already
        confirmed and (for the escalation viewer) gated on liveness. With
        `reverify` the window runs `resolve --reverify [--story <key>]` instead
        (DW-524), whose own statement, confirm and resume happen there."""
        what = "re-verify" if reverify else "resolve"
        try:
            if reverify:
                win_id = launch.start_resolve_detached(
                    self.project, run_id, reverify=True, story=story
                )
            else:
                # Two positionals only: the plain resolve call shape is a contract
                # existing callers and stubs rely on.
                win_id = launch.start_resolve_detached(self.project, run_id)
        except launch.LaunchError as e:
            self.notify(str(e), severity="error")
            return
        if not win_id:
            self.notify(f"{what} launched but its window id was not captured", severity="error")
            return
        if not launch.ctl_window_reachable(self.project, run_id, win_id):
            # Not an error and not a reason to abort: this attach targets the id
            # in hand, so the resolve session itself is reached correctly. What
            # is lost is reach for *later* verbs: `a`/`x` refuse an untagged
            # window (#750), so they may miss this one.
            self.notify(
                f"{what} launched but its window tag did not land or could not be "
                "confirmed — later attach/stop may miss it",
                severity="warning",
            )
        launch.select_ctl_window_id(win_id)
        self._attach_to_target(launch.ctl_target(self.project), return_window=win_id)

    # -------------------------------------------------------- HITL pause review

    def action_review_pause(self) -> None:
        """Open the stage-appropriate review viewer for the selected paused run.
        Each viewer's actions call the exact code paths the CLI uses (resume,
        reset-to-draft + resume, rearm + resume, resolve, stop) — no duplicated
        logic. Pause kind is read from RunState.paused_stage."""
        selected = self._paused_selection()
        if selected is None:
            return
        run_id, run_dir, state = selected
        stage = state.paused_stage
        if stage == PAUSE_PLAN_CHECKPOINT and self._ticket_pick_pause(state):
            # a refined ticket's story-file approval: no plan yet, the reason names
            # the story file, and resume approves it
            self._review_gate(run_id, run_dir, state)
        elif stage == PAUSE_PLAN_CHECKPOINT:
            self._review_plan_checkpoint(run_id, run_dir, state)
        elif stage == PAUSE_STORY_CHECKPOINT:
            self._review_story_checkpoint(run_id, run_dir, state)
        elif stage == PAUSE_ESCALATION:
            self._review_escalation(run_id, run_dir, state)
        elif stage in (PAUSE_SPEC_APPROVAL, PAUSE_EPIC_BOUNDARY, *_SPECLESS_STAGES):
            self._review_gate(run_id, run_dir, state)
        else:
            self.notify(f"no review viewer for pause stage {stage!r}", severity="warning")

    def _paused_selection(self) -> tuple[str, Path, RunState] | None:
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return None
        run_dir = self.project / RUNS_DIR / run_id
        try:
            state = load_state(run_dir)
        except (OSError, KeyError, ValueError):
            self.notify(f"state for run {run_id} is unreadable", severity="error")
            return None
        if not state.paused:
            self.notify("run is not paused — nothing to review", severity="warning")
            return None
        return run_id, run_dir, state

    def _review_plan_checkpoint(self, run_id: str, run_dir: Path, state: RunState) -> None:
        spec_path, spec_text, readable = self._paused_spec(state)
        modal = SpecReviewModal(
            title="plan checkpoint — review the planned spec before implementation",
            subtitle=self._story_subtitle(state),
            spec_path=spec_path,
            spec_text=spec_text,
            unreadable=not readable,
            actions=[
                ("approve", "Approve & resume", "primary"),
                ("replan", "Request replan", "warning"),
            ],
        )

        def done(verb: str | None) -> None:
            if verb == "approve":
                self._do_resume(run_id)
            elif verb == "replan":
                if spec_path is None:
                    self.notify("no spec file to reset for replan", severity="error")
                    return
                ticket: tuple[str, TicketBinding] | None = None
                if state.source == worksource.SOURCE_TICKETS:
                    # R13: a ticket's plan is re-opened only through the chokepoint,
                    # so a paused task with no recorded binding has no ref to mark.
                    task = self._paused_task(state)
                    if task is None or task.ticket is None:
                        self.notify(
                            "replan: the paused ticket has no recorded binding — not resuming",
                            severity="error",
                        )
                        return
                    ticket = (task.story_key, task.ticket)
                self._do_replan(
                    run_id,
                    spec_path,
                    self._paused_spec_root(state),
                    root_identity=self._paused_spec_root_identity(state),
                    ticket=ticket,
                )

        self.push_screen(modal, done)

    def _review_gate(self, run_id: str, run_dir: Path, state: RunState) -> None:
        label = widgets.pause_label(state.paused_stage or "", source=state.source)[0] or "gate"
        closure = (
            state.source == worksource.SOURCE_TICKETS and state.paused_stage == PAUSE_EPIC_BOUNDARY
        )
        spec_path, spec_text, readable = (
            (None, "", True)
            if closure or state.paused_stage in _SPECLESS_STAGES or self._ticket_pick_pause(state)
            else self._paused_spec(state)
        )

        def done(verb: str | None) -> None:
            if verb == "resume":
                self._do_resume(run_id)
            elif verb == "close-epic":
                if self._mux_missing() or self._resolve_blocked_by_liveness(run_id, run_dir):
                    return
                self._launch_resolve(run_id)

        if spec_path is None:
            # Spec-less gates: story-gate fires before the story is registered in
            # state.tasks (deliberate, so a resume re-picks and re-asks the ledger)
            # and epic-boundary has no story key. The pause reason is the payload.
            # A story gate is ALWAYS about the ledger, never a spec, so it takes
            # this arm even when the task carries a spec_file (DW-243: a sweep
            # bundle re-armed after a dev escalation keeps its spec_file, and its
            # intent-regeneration refusal pauses at this stage) — the repair steer
            # is in the reason, which the spec viewer would hide. An environment
            # pause (DW-523) is the same shape: the failed probe and its remedy
            # are the reason, and the only action is resume. So are the tickets
            # pick pauses (hitl, refine, tree): the ticket is not in state.tasks yet.
            # So is a parallel coordinator's worker drain: the reason names each
            # blocking worker run and its remedy, then the parent resume.
            # A tickets epic boundary is an epic awaiting closure: its paused key
            # is the epic slug, and the viewer leads with the recorded verdict and
            # the retrospective's path, read from state.json alone.
            subtitle = (
                self._story_subtitle(state)
                if state.paused_story_key
                else Text(f"run {run_id}", style="bold")
            )
            reason = state.paused_reason or ""
            actions: list[tuple[str, str, str]] = []
            if closure:
                reason = f"{self._epic_closure_summary(state)}\n\n{reason}"
                # A refusal cause offers no verb: its reason names the step.
                if isinstance(
                    tickets_source.epic_close_target(state), tickets_source.EpicCloseTarget
                ):
                    actions.append(("close-epic", "Close with bmad-agent-po", "warning"))
            self.push_screen(
                PauseReasonModal(
                    title=f"{label} — pause reason",
                    subtitle=subtitle,
                    reason=reason,
                    actions=actions,
                ),
                done,
            )
            return
        modal = SpecReviewModal(
            title=f"{label} — review the finalized spec",
            subtitle=self._story_subtitle(state),
            spec_path=spec_path,
            spec_text=spec_text,
            unreadable=not readable,
            actions=[("resume", "Approve & resume", "primary")],
        )
        self.push_screen(modal, done)

    def _ticket_pick_pause(self, state: RunState) -> bool:
        """A tickets pause raised at pick time, before its ticket is recorded in
        state.tasks: there is no plan to show, and the reason is the payload."""
        return state.source == worksource.SOURCE_TICKETS and self._paused_task(state) is None

    def _epic_closure_summary(self, state: RunState) -> str:
        """The epic-closure viewer's head: the retrospective verdict the engine
        recorded for the paused epic (`RunState.ticket_epic_closures`) and the path
        the retrospective lives at (`ticketlayout.retrospective_doc`, as
        `TicketsEngine._retro_doc` spells it: the epic folder sits in the
        initiative's `tickets/` folder, or in the initiative folder in the flat
        layout). The recorded folder is rebased onto the live project
        (`runs.rebase_recorded_project_path`), so a moved project names the
        retrospective the run will read. Only the layout probe stats a directory;
        no file is read. A probe fault is shown with the fault and the flat-layout
        path as a guess, never as the located document: the summary is advisory
        and never fails the viewer."""
        slug = state.paused_story_key or ""
        verdict = state.ticket_epic_closures.get(slug) if slug else None
        lines = [
            (
                f"retrospective verdict: {verdict}"
                if verdict
                else "retrospective verdict: none recorded for this epic"
            )
        ]
        if slug and state.initiative_folder:
            folder = runs.rebase_recorded_project_path(
                Path(state.initiative_folder), state, self.project
            )
            try:
                retro = ticketlayout.retrospective_doc(folder, slug)
            except OSError as exc:
                flat = folder / slug / f"{slug}-retrospective.md"
                lines.append(
                    f"retrospective: location unknown — layout probe of "
                    f"{folder / ticketlayout.TICKETS} failed ({exc}); "
                    f"flat-layout guess: {flat}"
                )
            else:
                lines.append(f"retrospective: {retro}")
        return "\n".join(lines)

    @staticmethod
    def _checkpoint_gate_line(review_cycle: int) -> str:
        """The story-checkpoint card's gate line, derived from real task state.

        A done_checkpoint fires only after the story's verify + review gates
        passed and it committed, so the pass is backed by the commit's existence
        — but we do not persist per-command verify output, so we state the gates
        cleared plus the follow-up review-cycle count the task actually records,
        never a blanket hardcoded "verification passed" claim."""
        if review_cycle == 0:
            note = "no follow-up review cycles"
        elif review_cycle == 1:
            note = "1 follow-up review cycle"
        else:
            note = f"{review_cycle} follow-up review cycles"
        return f"verify + review gates passed · {note}"

    def _review_story_checkpoint(self, run_id: str, run_dir: Path, state: RunState) -> None:
        story_key = state.paused_story_key or "?"
        task = state.tasks.get(story_key)
        commit = ""
        tokens = "-"
        # Defensive default: a done_checkpoint implies a commit, but if none is
        # recorded say so rather than assert a verify outcome we cannot back.
        verify_line = "no commit recorded for this story"
        if task is not None:
            if task.commit_sha:
                subject = self._commit_subject(task.commit_sha)
                commit = f"{task.commit_sha[:12]} {subject}".strip()
                verify_line = self._checkpoint_gate_line(task.review_cycle)
            weight = state.cache_read_weight()
            raw = task.tokens.total
            if raw:
                tokens = f"{task.tokens.weighted_total(weight):,} ({raw:,} raw)"
        modal = StoryCheckpointModal(
            story_key=story_key,
            title=self._story_context(state, story_key)[0],
            commit=commit,
            verify_line=verify_line,
            tokens=tokens,
        )

        def done(verb: str | None) -> None:
            if verb == "continue":
                self._do_resume(run_id)
            elif verb == "stop":
                self._stop_run_worker(run_id, run_dir)

        self.push_screen(modal, done)

    def _review_escalation(self, run_id: str, run_dir: Path, state: RunState) -> None:
        if self._deferred_pause_reverify(run_id, run_dir, state):
            return
        story_key = state.paused_story_key or "?"
        task = state.tasks.get(story_key)
        expected_generation = task.generation if task is not None else None
        spec_path, spec_text, readable = self._paused_spec(state)
        title, description = self._story_context(state, story_key)
        restore_recorded = self._restore_recorded(run_dir, story_key)
        modal = EscalationModal(
            story_key=story_key,
            title=title,
            description=description,
            # `_blocking_condition` reduces the read-failure body to "" like any
            # other text without a halt block, so an unreadable spec would render
            # "(no blocking condition recorded)" — indistinguishable from a spec that
            # was read fine and simply halted without one. The verdict has to be
            # carried in, and it also REFUSES both verbs: re-arm flips the spec's
            # frontmatter, strips its result and re-stamps the baseline, which is not
            # an action to take on evidence nobody could read.
            blocking=self._blocking_condition(spec_text),
            unreadable=not readable,
            sentinel_kind=self._sentinel_kind(state, story_key),
            resolution_ready=resolve.resolution_path(run_dir, story_key).is_file(),
            engine_live=_engine_possibly_live(run_dir),
            restore_recorded=restore_recorded,
        )

        def done(verb: str | None) -> None:
            if verb == "resolve":
                if self._mux_missing() or self._resolve_blocked_by_liveness(run_id, run_dir):
                    return
                self._launch_resolve(run_id)
            elif verb == "rearm":
                self._do_rearm(
                    run_id,
                    run_dir,
                    story_key,
                    restore_recorded=restore_recorded,
                    expected_generation=expected_generation,
                )

        self.push_screen(modal, done)

    @staticmethod
    def _restore_recorded(run_dir: Path, story_key: str) -> bool:
        """True when resolution.json records — or, being unreadable, MAY record —
        a restore_patch. The TUI re-arm path is a plain from-scratch re-drive
        (only the CLI resolve flow honors the latch, because a stale marker is
        indistinguishable from a fresh one here), so a recorded restore must be
        surfaced rather than silently dropped."""
        if not resolve.resolution_path(run_dir, story_key).is_file():
            return False
        try:
            doc = resolve.read_resolution(run_dir, story_key)
        except resolve.ResolutionError:
            return True  # can't prove it carries no restore — surface the warning
        return bool(doc and doc.get("restore_patch"))

    # --------------------------------------------------- shared pause code paths

    def _do_resume(self, run_id: str) -> None:
        """Resume a paused run — the `bmad-loop resume` / `e` path, minus the
        confirm modal (the viewer was the confirmation). Guards tmux + a
        possibly-live engine so an approve/continue can't double-drive. No
        control-alias gate here: this path mutates nothing before the launch,
        and the launcher itself refuses at the mutation's chokepoint
        (`launch.start_detached`) — the LaunchError lands in the except below."""
        if self._mux_missing():
            return
        run_dir = self.project / RUNS_DIR / run_id
        if _engine_possibly_live(run_dir):
            self.notify(f"run {run_id} may still be live — stop it first", severity="warning")
            return
        # Surface the shared ledger refusal here before it disappears into the
        # detached CLI window. The probe owns the wording and scope (DW-270).
        refusal = runs.unreadable_sweep_ledger(self.project, run_dir)
        if refusal is not None:
            self.notify(refusal, severity="error", markup=False)
            return
        try:
            win_id = launch.resume_detached(self.project, run_id)
        except launch.LaunchError as e:
            self.notify(str(e), severity="error")
            return
        if not win_id:
            # The resume itself is running; only reach is lost, so `a`/`x` may
            # miss its window. Warn instead of masking it behind the success
            # toast. resume_detached reports an uncaptured id and an unproven
            # tag through this one signal: both leave the operator in the same
            # place.
            self.notify(
                "resume launched but its window id was not captured or its tag did "
                "not land — attach/stop may miss it",
                severity="warning",
            )
        self.notify(
            f"resume of {run_id} launched (control session {launch.ctl_session(self.project)})"
        )

    def _do_replan(
        self,
        run_id: str,
        spec_path: Path,
        confine_root: Path,
        *,
        root_identity: os.stat_result | None = None,
        ticket: tuple[str, TicketBinding] | None = None,
    ) -> None:
        """Request-replan: reset the planned spec to draft + strip its Auto Run
        Result, then resume — the next dispatch re-enters step-02 planning. Uses
        the same devcontract primitives the engine's repair path uses.

        `ticket` is `(paused key, its recorded binding)` for a tickets-mode run.
        The plan is
        then re-opened to `draft` only through `TicketTree.mark(reason="replan")`,
        on a worker thread (`_ticket_replan_worker`), never by a raw frontmatter
        write; the Auto Run Result is left alone.

        `confine_root` arrives from the caller (`_paused_spec_root`) rather than being
        `self.project` here: this method has no task in scope, and the root these two
        writers validate against must be the SAME claim about which tree owns the spec
        that `_paused_spec` anchored the path on. `runs.task_spec_root`'s docstring
        carries the rationale — a `confine_root` that disagrees with the anchor is not
        REFUSED, it silently drops both writes to the plain no-follow arm and loses the
        confined arm's O_NOFOLLOW walk (#593) with no signal at all.

        `root_identity` pins `confine_root` when it is the run's worktree mount
        (`_paused_spec_root_identity`, DW-423): a mount swapped for a link refuses the
        reset with `UnconfinedWriteError` — the error notice below, no resume — rather
        than landing the replan outside the repository."""
        # Guard a possibly-live engine BEFORE mutating the spec — a draft-reset +
        # strip under a still-running session would race its writes (the rearm path
        # already checks liveness first; match it so replan can't corrupt a live
        # drive, and only then does _do_resume re-check before relaunching).
        # The control-alias gate sits equally early: the child `bmad-loop resume`
        # would refuse such a run anyway, and a spec rewritten ahead of that
        # refusal is the mutate-then-refuse shape the CLI entry gates closed.
        if self._blocked_by_control_alias(run_id):
            return
        run_dir = self.project / RUNS_DIR / run_id
        if self._resolve_blocked_by_liveness(run_id, run_dir):
            return
        if not spec_path.is_file():
            # `reset_spec_status` returns False for an ABSENT spec and for one with no
            # frontmatter status alike, and the shared notice below blamed the
            # frontmatter for both. Now that the path is re-anchored on the run's own
            # tree, an absent spec is the signal that the ANCHORING is wrong, so it
            # earns its own message naming the path actually consulted.
            self.notify(f"replan: no spec at {spec_path} — not resuming", severity="error")
            return
        if ticket is not None:
            key, binding = ticket
            self._ticket_replan_worker(
                run_id, run_dir, spec_path, confine_root, key, binding, root_identity
            )
            return
        # The resume's parallel fan-out refusal (`runsetup.parallel_source_conflict`),
        # judged before the reset: the detached resume this gesture ends in refuses
        # a sprint run under `max_parallel > 1` only after the plan was re-opened.
        # An unreadable policy or state skips this early exit only; the resume's own
        # reads refuse it.
        try:
            live_scm = self._load_policy().scm
            recorded = load_state(run_dir)
        except (policy.PolicyError, OSError, KeyError, ValueError):
            pass
        else:
            if refusal := runsetup.parallel_source_conflict(recorded, live_scm):
                self.notify(f"{refusal} — not replanning", severity="error")
                return
        try:
            reset = devcontract.reset_spec_for_replan(
                spec_path, confine_root=confine_root, root_identity=root_identity
            )
        except (OSError, UnicodeDecodeError, verify.FrontmatterWriteError) as e:
            # FrontmatterWriteError is not an OSError: a spec whose `status:` is a
            # block scalar or a flow mapping reads fine and fails the WRITE. It
            # lands in the same notice as a permissions failure because it has the
            # same shape for the operator — the replan did not happen and the run
            # is not resumed — and because an uncaught raise inside a Textual
            # worker takes the dashboard down instead of saying so.
            #
            # UnicodeDecodeError is a ValueError, so neither sibling arm caught it and
            # `reset_spec_status` decodes STRICTLY (`read_bytes().decode("utf-8")`).
            # That raise became reachable when `_paused_spec` started degrading a
            # non-UTF-8 spec in place instead of raising at render: the operator can now
            # open the modal on one and press replan, which is precisely the event-loop
            # crash the read-side fix exists to prevent.
            self.notify(f"replan failed: {e}", severity="error")
            return
        if not reset:
            # honor the reset bool: nothing was flipped (the spec has no frontmatter
            # status, or is already draft), so the next dispatch would NOT re-enter
            # planning. Surface it instead of a misleading "reset" notice + resume.
            self.notify(
                "replan: could not reset the plan to draft (no frontmatter status?) — not resuming",
                severity="error",
            )
            return
        self.notify("plan reset to draft — the next dispatch re-plans")
        self._do_resume(run_id)

    @work(thread=True, group="lifecycle")
    def _ticket_replan_worker(
        self,
        run_id: str,
        run_dir: Path,
        plan: Path,
        tree_root: Path,
        key: str,
        binding: TicketBinding,
        root_identity: os.stat_result | None,
    ) -> None:
        """Re-open a ticket's plan to `draft` through the chokepoint, then resume.

        A worker because `mark` spawns `tickets.py` (bounded by its timeout), which
        must not run on the message loop. The worktree-isolation and ticket-store
        refusals the detached resume makes are taken first, lock-free as `_do_rearm`
        takes them, the store one with the topology the run recorded: a layout or a
        store that changed while the run was paused would refuse the resume only
        after the plan was re-opened. The state
        lock is then taken without waiting, as `_do_rearm` takes it, and the pause and
        liveness are re-read under it: a resume that won the race owns the run. The
        re-read pause must still be `key`'s with the `binding` the modal showed, or
        another controller has moved the run to a newer checkpoint the operator never
        reviewed. `tree_root` is the plan's live root (`_paused_spec_root`), the tree a
        re-arm marks through too, pinned from the re-read state as a re-arm pins it
        (`runs.recorded_tree_pin`: a chained run's parent and child folder in the main
        checkout, its child in a mount). `root_identity` pins it as it pins the stories-mode
        reset (DW-423): a worktree mount swapped for a link refuses before the tree's
        `tickets.py` is run. Every UI update marshals through `call_from_thread`."""
        ref = binding.ref
        try:
            pol, deprecations = load_policy_noting_deprecations(self.project / POLICY_FILE)
            self.call_from_thread(self.note_policy_deprecations, deprecations)
            isolation = pol.unit_isolation
            recorded = load_state(run_dir)
        except (policy.PolicyError, OSError, KeyError, ValueError) as e:
            self.call_from_thread(
                self.notify,
                f"replan: cannot judge the ticket store ({e}) — not replanning",
                severity="error",
            )
            return
        try:
            paths = bmadconfig.load_paths(self.project, want_tickets=True)
        except bmadconfig.BmadConfigError:
            conflict = None  # `store_conflict` loads the same config and names the fault
        except OSError as e:
            self.call_from_thread(
                self.notify,
                f"replan: cannot read the project config ({e}) — not replanning",
                severity="error",
            )
            return
        else:
            try:
                paths = runs.paths_for_state(paths, recorded)
            except bmadconfig.BmadConfigError as e:
                conflict = str(e)  # a chained run whose config no longer names its parent
            else:
                conflict = bmadconfig.worktree_isolation_conflict(paths, isolation)
        if conflict is None:
            # a chained run's store is its child's, as `cli._store_initiative` judges it
            chained = (
                {} if recorded.parent_initiative is None else {"initiative": recorded.initiative}
            )
            conflict = ticketstore.store_conflict(
                self.project,
                worksource.SOURCE_TICKETS,
                isolation,
                recorded=runs.live_store_topology(recorded, self.project) or None,
                **chained,
            )
        if conflict is not None:
            self.call_from_thread(self.notify, conflict, severity="error")
            return
        try:
            with state_lock(run_dir, blocking=False):
                if _engine_possibly_live(run_dir):
                    self.call_from_thread(
                        self.notify,
                        f"run {run_id} may still be live — stop it first",
                        severity="warning",
                    )
                    return
                fresh = load_state(run_dir, pin=recorded)
                if fresh.paused_stage != PAUSE_PLAN_CHECKPOINT:
                    self.call_from_thread(
                        self.notify,
                        f"run {run_id} is no longer paused at a plan checkpoint — not replanning",
                        severity="warning",
                    )
                    return
                fresh_task = fresh.tasks.get(key)
                if (
                    fresh.paused_story_key != key
                    or fresh_task is None
                    or fresh_task.ticket != binding
                ):
                    self.call_from_thread(
                        self.notify,
                        f"run {run_id} is no longer paused at ticket {ref}'s plan checkpoint "
                        "— not replanning",
                        severity="warning",
                    )
                    return
                # The resume's parallel fan-out refusal (for a tickets run, unlanded
                # parallel units under a config that cannot coordinate them),
                # judged before the plan is re-opened, on the state the mark writes.
                if refusal := runsetup.parallel_source_conflict(fresh, pol.scm):
                    self.call_from_thread(
                        self.notify, f"{refusal} — not replanning", severity="error"
                    )
                    return
                require_root_pinned(tree_root, root_identity)
                pin, folder = runs.recorded_tree_pin(fresh, self.project, tree_root)
                mark = _replan_ticket_tree(tree_root, pin, folder=folder).mark(
                    ref,
                    "draft",
                    reason="replan",
                    expected_plan=plan,
                    journal=Journal(run_dir, pin=fresh),
                )
        except LockUnavailableError:
            self.call_from_thread(
                self.notify,
                f"run {run_id} is busy (another resume or re-arm holds it) — not replanning",
                severity="warning",
            )
            return
        except tickettree.TicketsError as e:
            self.call_from_thread(
                self.notify,
                f"replan failed: tickets.py {e.kind}: {e} — not resuming",
                severity="error",
            )
            return
        except (OSError, KeyError, ValueError, bmadconfig.BmadConfigError) as e:
            self.call_from_thread(
                self.notify, f"replan failed: {e} — not resuming", severity="error"
            )
            return
        if mark.outcome != "written":
            self.call_from_thread(
                self.notify,
                f"replan: ticket {ref}'s plan is already `{mark.after}` — not resuming",
                severity="error",
            )
            return
        self.call_from_thread(
            self.notify, f"ticket {ref}'s plan reset to draft — the next dispatch re-plans"
        )
        self.call_from_thread(self._do_resume, run_id)

    def _echo_rearm_events(self, run_dir: Path, before: list[dict[str, Any]] | None) -> None:
        """Toast the re-arm records `cli._echo_rearm_events` prints, same table.

        Reads through `runs.journal_entries_or_none`, shared with the CLI so the two
        surfaces cannot drift on robustness the way they drifted on routing. Both ends
        of the diff must be readable: a failed FIRST read degraded to `[]` would set the
        watermark to zero and replay every historical record as a fresh toast, so an
        unreadable journal costs the echo and keeps the gesture.

        The table's `next_step` is deliberately dropped: it reads "... before
        resuming", and this path resumes in the same gesture.

        This is abort-only diagnostic recovery. A raised call has no authoritative
        outcome, so this path must not infer a hold from partial journal residue.
        """
        after = runs.journal_entries_or_none(run_dir)
        if before is None or after is None:
            return
        for entry in after[len(before) :]:
            notice = runs.rearm_event_notice(entry)
            if notice is None:
                continue
            severity, message, _next_step = notice
            self.notify(message, severity="warning" if severity == "warning" else "information")

    def _echo_rearm_notices(self, notices: tuple[runs.RearmNotice, ...]) -> None:
        """Toast a successful re-arm's authoritative notices in append order."""
        for notice in notices:
            self.notify(
                notice.message,
                severity="warning" if notice.severity == "warning" else "information",
            )

    def _do_rearm(
        self,
        run_id: str,
        run_dir: Path,
        story_key: str,
        *,
        restore_recorded: bool = False,
        expected_generation: int | None = None,
    ) -> None:
        """Re-arm a resolved escalation + resume — the `resolve --no-interactive`
        path (rearm_escalation handles sentinel auto-delete-with-preservation)."""
        # Ahead of rearm_escalation for the same reason cmd_resolve gates at
        # entry: a run left re-armed-but-not-running by the child's refusal.
        if self._blocked_by_control_alias(run_id):
            return
        if self._resolve_blocked_by_liveness(run_id, run_dir):
            return
        # DW-204/DW-230: the same probe `cli.cmd_resume` and `cli.cmd_resolve` take,
        # taken here beside the two gates above. The detached child this gesture ends
        # in would refuse for the same reason, but only AFTER `rearm_escalation` has
        # spent the escalation, and it would refuse into a pane nobody opens — so the
        # refusal is raised here, on screen, with the escalation still armed. The
        # probe answers or declines; this surface owns the channel (a toast, where the
        # CLI prints to stderr). `_do_resume` also probes before launching so plain
        # resume shows the refusal on the dashboard too (DW-270).
        # Since DW-234 the probe refuses an OS-refused read too, with the same
        # repair route the CLI prints, so there is nothing left to catch here.
        refusal = runs.unreadable_sweep_ledger(self.project, run_dir)
        if refusal is not None:
            self.notify(refusal, severity="error")
            return
        # The LIVE isolation mode (and the stories source a sweep's store is judged
        # under), read once and used below. `runs.rearm_escalation`
        # requires it: how the re-drive WILL run is a policy question, and the recorded
        # `task.worktree_path` answers only how the escalated attempt ran — the two part
        # company on exactly the mid-run policy edit the conflict check below is also
        # about.
        #
        # Unreadable REFUSES here, unlike the launch guard above and unlike this block's
        # own previous disposition. That fall-through was correct while the policy fed
        # one optional CHECK: "no conflict" and "could not look" are different answers
        # and neither blocks a launch the detached CLI will re-read the same file for.
        # It is not correct for an INPUT to a repair write. Without the mode this
        # gesture cannot say which ref the re-drive reads, so it would flip the spec and
        # then tell the operator to put the correction in a tree picked by a default —
        # silently, and unrecoverably, since a re-arm consumes the escalation.
        # `cli.cmd_resolve` raises on the same unreadable file before it re-arms.
        try:
            live_policy = self._load_policy()
        except (policy.PolicyError, OSError) as e:
            self.notify(
                f"cannot read policy.toml to determine the re-drive's isolation mode "
                f"({e}) — fix it, then re-arm; the story is still escalated",
                severity="error",
            )
            return
        isolation = live_policy.unit_isolation
        # The lock-free read the locked re-read below is pinned to; None (unread,
        # or unreadable) leaves that re-read the first, by path.
        recorded: RunState | None
        try:
            recorded = load_state(run_dir)
        except (OSError, KeyError, ValueError):
            recorded = None  # the locked re-read below names an unreadable state
        # The resume's parallel fan-out refusal (`cli._reject_parallel_source`,
        # the same predicate and text), taken before any write: the detached
        # `bmad-loop resume` this gesture ends in refuses it only AFTER
        # `rearm_escalation` has spent the escalation. Judged on the live
        # `[scm]` read above, so the refusal is about the policy the resume reads.
        if recorded is not None and (
            refusal := runsetup.parallel_source_conflict(recorded, live_policy.scm)
        ):
            self.notify(refusal, severity="error")
            return
        # Same seam as `cli.cmd_resolve`, for the same reason and at the same moment:
        # `runs.rearm_escalation` reads the persisted code root back out of the run
        # state, and only a process that has just read config.yaml can tell whether a
        # `repo_root:` edit made while the run was paused has moved it. Resume re-stamps
        # it, but this gesture re-arms BEFORE it resumes, so the mirror has to be aimed
        # here or the re-arm advances the baseline in the tree the run has left.
        try:
            paths = bmadconfig.load_paths(self.project)
        except (bmadconfig.BmadConfigError, OSError) as e:
            paths = None
            self.notify(
                f"cannot read the project config to confirm the code root ({e}) — "
                "re-arming against the root this run recorded",
                severity="warning",
            )
        else:
            # Same hoist as `cli.cmd_resolve`, for the same reason: this gesture
            # re-arms and THEN resumes, so the isolation refusal the detached CLI makes
            # in `_resume_paused_run` landed after the re-stamp had persisted the
            # unsupported root and `rearm_escalation` had advanced the attempt baseline
            # against it. The operator saw "re-armed <story>" and then a pane that
            # refused, with the story no longer escalated for `resolve` to correct.
            #
            # Reads the mode hoisted above rather than loading policy.toml a second
            # time: two reads of one file in one gesture can disagree under a concurrent
            # edit, and the refusal must be about the same mode the re-arm is told.
            conflict = bmadconfig.worktree_isolation_conflict(paths, isolation)
            if conflict is None:
                # the sweep's initiative pin and the ticket-store refusal
                # `_prepare_resume_locked` makes next, with the topology the run
                # recorded (tickets mode only), on the lock-free read above
                if recorded is not None:
                    try:
                        paths = runs.paths_for_state(paths, recorded)
                    except bmadconfig.BmadConfigError as e:
                        conflict = str(e)  # a chained run's config no longer names its parent
                    else:
                        conflict = runsetup.sweep_initiative_conflict(
                            recorded, paths, rerooted=True
                        )
                if recorded is not None and conflict is None:
                    # a chained run's store is its child's (`cli._store_initiative`)
                    chained = (
                        {}
                        if recorded.parent_initiative is None
                        else {"initiative": recorded.initiative}
                    )
                    conflict = ticketstore.store_conflict(
                        self.project,
                        runs.judged_store_source(
                            recorded,
                            ticketstore.sweep_store_source(paths, live_policy.stories.source),
                        ),
                        isolation,
                        recorded=runs.live_store_topology(recorded, self.project) or None,
                        **chained,
                    )
            if conflict is not None:
                self.notify(conflict, severity="error")
                return
        before_entries = runs.journal_entries_or_none(run_dir)
        outcome: runs.RearmOutcome | None = None
        contended = False
        try:
            # `blocking=False` because this runs ON the message loop — the reason
            # `_guarded` and `_commit_subject` bound their git calls at `timeout_s=5`.
            # `_do_rearm` carries no `@work`, and its only caller is the synchronous
            # `push_screen` dismiss callback, so the acquisition happens inline: on
            # POSIX a blocking wait is UNBOUNDED (`fcntl.flock` does not time out),
            # and the rival that holds this lock is typically `cli._prepare_resume_locked`,
            # which holds it across config, skills, profiles and a git preflight each
            # bounded only by `[limits] git_timeout_s` (120s by default). The whole
            # dashboard freezes for that span, and the `_engine_possibly_live` gate on
            # the modal does not head it off: `resume` takes the lock FIRST and
            # publishes its pid LAST, so for that entire window liveness still reads
            # dead and only the lock objects (the same window `cmd_clean` documents).
            #
            # Refusing loses nothing a wait would have won, either: the post-lock
            # liveness re-check below is what the waiter would reach, and against a
            # rival resume it refuses anyway. So the wait's only product is the freeze.
            with state_lock(run_dir, blocking=False):
                # Repeat the liveness decision after exclusion.  Config/policy work
                # above is deliberately lock-free; only this bounded restamp+re-arm
                # mutation gesture is serialized.
                if self._resolve_blocked_by_liveness(run_id, run_dir):
                    return
                fresh_state = load_state(run_dir, pin=recorded)
                fresh_task = fresh_state.tasks.get(story_key)
                if (
                    not runs.escalation_resolvable(fresh_state)
                    or fresh_task is None
                    or fresh_task.phase != Phase.ESCALATED
                ):
                    self.notify(
                        f"run {run_id} is no longer paused at escalation for {story_key} "
                        "— not re-arming",
                        severity="warning",
                    )
                    return
                if expected_generation is not None and fresh_task.generation != expected_generation:
                    self.notify(
                        f"the escalation for {story_key} changed while its review was open "
                        "— not re-arming",
                        severity="warning",
                    )
                    return
                # The parallel fan-out refusal, re-judged on the state the re-arm
                # writes: the lock-free judgment above skips a state it could not
                # read, and nothing else stops this re-arm before the detached
                # resume refuses it.
                if refusal := runsetup.parallel_source_conflict(fresh_state, live_policy.scm):
                    self.notify(refusal, severity="error")
                    return
                if paths is not None:
                    # the initiative pin, re-judged on the state the re-arm writes:
                    # the lock-free judgment above skips a state it could not read,
                    # and then `paths` are the loaded ones, never re-rooted
                    if (
                        pinned := runsetup.sweep_initiative_conflict(
                            fresh_state, paths, rerooted=recorded is not None
                        )
                    ) is not None:
                        self.notify(pinned, severity="error")
                        return
                    if (moved := runs.restamp_code_root(run_dir, paths.repo_root)) is not None:
                        self.notify(moved, severity="warning")
                outcome = runs.rearm_escalation(
                    run_dir,
                    story_key,
                    isolated_redrive=isolation == "worktree",
                    # The live project this dashboard was launched against, matching
                    # `cli.cmd_resolve`: the re-arm's spec writes have to land in the tree
                    # the operator is looking at, not in the one the run recorded at launch.
                    # `self.project` rather than `paths.project` because the `load_paths`
                    # arm above may have degraded without binding `paths` at all.
                    project_root=self.project,
                    # DW-11. This gesture runs no resolve session, so it accepted nothing:
                    # the escalation watermark must not advance. A `resolution.json` on
                    # disk is NOT evidence to the contrary here — `_restore_recorded`
                    # already records the governing fact for this surface, that a stale
                    # marker is indistinguishable from a fresh one, which is why this path
                    # declines the restore latch too. Stamping on its presence would bury
                    # escalations raised since the marker was written.
                    resolution_recorded=False,
                )
        except LockUnavailableError:
            # ORDER IS LOAD-BEARING: `LockUnavailableError` SUBCLASSES `OSError`, so
            # this arm must precede the one below or contention is reported as
            # "re-arm failed" — a fault the operator would go looking for — and the
            # non-blocking acquire above buys nothing at all.
            #
            # Caught here and NOT folded into that arm for `cmd_clean`'s reason: a
            # bare `except OSError` cannot tell "someone else has this run" from
            # `platform_util.UnconfinedWriteError`, and filing a containment refusal
            # as a benign "busy" is the exact fold those two classes exist to prevent.
            contended = True
            self.notify(
                f"run {run_id}: run state locked by another process — not re-arming; "
                "wait for it to finish, then re-arm",
                severity="warning",
            )
            return
        except (RearmError, OSError, runs.StateRootError) as e:
            self.notify(f"re-arm failed: {e}", severity="error")
            return
        finally:
            # In the `finally`, matching `cli.cmd_resolve`. `_stale_restore_residue`
            # journals BEFORE the re-stamp block that raises `RearmError`, so on that
            # path the records were already written and returning early threw them
            # away — including the commits PAIR (`stale-restore-commits` when the probe
            # answered, `rearm-commits-probe-failed` when it could not), whose whole
            # point is that nothing else will tell the human. This surface used to
            # `return` there while the CLI echoed, so the two DID drift on the abort
            # path even after they were unified on routing — and an abort is when the
            # residue matters most: the re-arm half-ran and the operator has to decide
            # what to do with the tree.
            #
            # `not contended` because this recovery is for a gesture that RAN and
            # aborted. A refused acquisition ran nothing, so every record appended
            # between the read above and the refusal belongs to the HOLDER — echoing
            # the rival's re-arm as this one's residue.
            if outcome is None and not contended:
                self._echo_rearm_events(run_dir, before_entries)
        assert outcome is not None
        self._echo_rearm_notices(outcome.notices)
        if restore_recorded:
            self.notify(
                "recorded restore patch NOT honored — this re-arm re-drives from "
                "scratch (only `bmad-loop resolve` applies a restore)",
                severity="warning",
            )
        self.notify(f"re-armed {story_key}")
        if outcome.hold_resume:
            # The half of the gesture that still worked is kept: the story IS re-armed
            # and persisted. What stops is the resume this surface folds in behind it,
            # because the warning above proved the re-drive would read a spec it cannot
            # route on and burn the escalation.
            #
            # The step is PROPAGATED from the record that held (`hold_next_step`) rather
            # than hardcoded. Four records hold and their remedies differ — commit the
            # spec, commit `SPEC.md` / `stories.yaml`, correct the spec in the MAIN
            # checkout, or restore the recorded spec PATH — and the one literal this
            # branch used to print was impossible to follow on two of them. The literal
            # survives only as the fallback for a holding record whose render carries no
            # step at all.
            #
            # Composed rather than concatenated: every `next_step` ends in "before
            # resuming", which is true here (this hold is what stops the fold-in) but
            # reads as a contradiction next to an imperative to resume. So the resume's
            # absence leads, the step follows as the operator's own sentence, and the
            # tail says the run is still there to resume from this screen once it is
            # done — instead of ordering a resume in the same breath as a hold.
            step = outcome.hold_next_step or "Commit the corrected spec before resuming"
            self.notify(
                f"not resuming in this gesture. {step} — the run stays paused and "
                "resumable from this screen.",
                severity="warning",
            )
            return
        self._do_resume(run_id)

    def _resolve_blocked_by_liveness(self, run_id: str, run_dir: Path) -> bool:
        if _engine_possibly_live(run_dir):
            self.notify(f"run {run_id} may still be live — stop it first", severity="warning")
            return True
        return False

    def _blocked_by_control_alias(self, run_id: str) -> bool:
        """Refuse to mutate persisted state for a run whose id aliases a
        control session (`ctl`, `ctl-<16 hex>` — the CLI's resume/resolve
        gates, mirrored): the launch it would end in is refused at the
        mutation chokepoint (`launch.start_detached`), so a spec reset or an
        escalation re-arm performed FIRST would strand the run in the mutated
        state. Only the paths that mutate before launching need this —
        `_do_replan` (spec draft-reset/strip) and `_do_rearm`
        (rearm_escalation); plain resume/resolve mutate nothing early and are
        covered by the launcher's own gate."""
        if runs.run_id_aliases_control_session(run_id):
            self.notify(
                f"run {run_id}: its agent session name is the control session's own — "
                "cannot be driven. Recover its work by hand, then `bmad-loop delete "
                f"{run_id}`",
                severity="error",
            )
            return True
        return False

    # ---------------------------------------------------- pause-context readers

    def _paused_task(self, state: RunState) -> StoryTask | None:
        """The paused story's task, or None when nothing is paused.

        One lookup for both `_paused_spec` (which anchors the READ) and
        `_paused_spec_root` (which supplies the destructive write's `confine_root`).
        The whole point of routing both through `runs.task_spec_path`/`task_spec_root`
        is that the anchor and the root must name one tree; two copies of the lookup
        would let them drift on the very state that decides it."""
        return state.tasks.get(state.paused_story_key) if state.paused_story_key else None

    def _paused_spec(self, state: RunState) -> tuple[Path | None, str, bool]:
        """(spec path, spec text, readable) for the paused story, or (None, "", True)
        when the task has no spec file (e.g. an ambiguous-match escalation).

        `readable` is False only when the spec could not be READ at the anchored path,
        which is the signal that the anchoring is wrong. It is returned rather than left
        for the renderer to infer, because the alternative is sniffing the body for the
        failure sentence — the failure text and a spec that merely opens with the same
        words are not distinguishable after the fact, and one of them must not disable
        an operator's approve button.

        The path is re-anchored through `runs.task_spec_path`, never `Path(...)` on the
        raw value: `model.StoryTask._serialized_worktree_path` persists an isolated
        unit's spec RELATIVE to the mounted worktree root and `from_dict` reads it back
        raw, so a bare `Path(task.spec_file)` resolves against the TUI process cwd —
        where the main checkout carries the same implementation-artifacts-relative
        path and answers with the WRONG tree's copy of the story spec."""
        task = self._paused_task(state)
        if task is None or not task.spec_file:
            return None, "", True
        # `live_spec_path`, not `task_spec_path`: the anchor is carried onto the
        # project this dashboard was launched against, the same mapping `_do_rearm`
        # hands `rearm_escalation`. Anchored on the recorded `state.project` alone, a
        # run opened from a moved project showed (and validated) the copy under the
        # old tree — unreadable once that tree is gone, which refused the very re-arm
        # the live mapping exists for; and when it still exists, the operator reviewed
        # one spec and re-armed a different, unreviewed one.
        path = runs.live_spec_path(task, state, self.project)
        try:
            # `errors="replace"` for the same reason `_commit_subject` uses it: a story
            # spec is agent- or human-authored, so an odd byte is a fact about the file,
            # not a reason to withhold it. Decoding strictly here cost the reviewer the
            # WHOLE document at a gate whose only purpose is reading it — and, because
            # every review surface calls this from the Textual event loop, an escaping
            # UnicodeDecodeError (a ValueError, so no OSError arm catches it) took the
            # dashboard down rather than rendering the fault.
            return path, path.read_bytes().decode("utf-8", errors="replace"), True
        except OSError as e:
            # An absent spec at the ANCHORED path is the signal that the anchoring is
            # wrong, so it must not reduce to "" — SpecReviewModal renders that as
            # "(empty spec)", which is also what a present-but-blank spec renders as.
            # Report the failure as the body so the two cases read differently, and
            # keep this arm to ABSENCE now that a decode fault degrades in place.
            return path, f"(spec could not be read — {e})", False

    def _paused_spec_root(self, state: RunState) -> Path:
        """The tree the paused story's spec is anchored on — and confined to.

        The mirror of `_paused_spec`'s anchor, kept as a sibling so the three read-only
        consumers keep the untouched two-value read. `_do_replan` WRITES the path
        `_paused_spec` returned, and `runs.task_spec_root` is the single definition
        backing both halves: an anchor and a `confine_root` that name different trees do
        not refuse, they silently degrade the write (#593).

        Both arms are carried onto the live project through the one mapping
        `_paused_spec` uses for the path (`runs.rebase_recorded_project_path`), so the
        two halves make one claim: the tree the operator opened the dashboard against,
        spelled by moving the recorded anchor lexically — which for the recorded
        project itself IS `self.project`. Spelling the no-task arm as `self.project`
        directly would be the same answer by a second route, and the point of routing
        both through the mapping is that they cannot drift. That arm is currently
        unreachable from the write path — `_review_plan_checkpoint`'s `done()`
        refuses a `None` `spec_path` before calling `_do_replan`, and `_paused_spec`
        returns `None` on BOTH of its arms (no task, and a task carrying no
        `spec_file`) — so this is about not leaving a second claim lying around for a
        future caller, not a live bug. A task with an empty `spec_file` still answers
        from `task_spec_root`, which needs no spec to name a tree."""
        task = self._paused_task(state)
        if task:
            return runs.live_spec_root(task, state, self.project)
        return runs.rebase_recorded_project_path(Path(state.project), state, self.project)

    def _paused_spec_root_identity(self, state: RunState) -> os.stat_result | None:
        """The pin for `_paused_spec_root` (DW-423) — kept beside it so the root and its
        identity stay one claim. `runs.live_spec_root_identity` answers it: the mount's
        identity when the root is the worktree mount, `None` for the project (and for
        the no-task arm, which is the project). Taken at the replan gesture, just
        before the writes it pins. The mount identity is compared against the
        mount's persisted mint-time record (`StoryTask.worktree_identity`, DW-446).
        This replan pin is the observer path: it never writes or re-binds a record,
        so a legacy paused run whose state predates it refuses the replan until a
        `resume` or a re-arm has recorded it. A TUI-launched re-arm (`_do_rearm`)
        goes through the locked `runs.rearm_escalation` and reconciles — backfill
        and `st_dev` re-bind, `runs.reconcile_root_identities` — like any re-arm."""
        task = self._paused_task(state)
        if task:
            return runs.live_spec_root_identity(task, state, self.project)
        return None

    def _story_subtitle(self, state: RunState) -> Text:
        key = state.paused_story_key or "?"
        title = self._story_context(state, key)[0]
        text = Text(key, style="bold")
        if title:
            text.append(f" — {title}")
        return text

    def _story_context(self, state: RunState, key: str) -> tuple[str, str]:
        """(title, description) from stories.yaml in stories mode, from the recorded
        ticket in tickets mode, else ("", "")."""
        if state.source == worksource.SOURCE_TICKETS:
            return self._ticket_context(state, key)
        if not worksource.resumed_traits_for(state.source).has_spec_folder or not state.spec_folder:
            return "", ""
        # `live_stories_root`, not `self.project` bare, for the reason `_sentinel_kind`
        # states below: BOTH feed one `EscalationModal` — this supplies its title and
        # description, that its sentinel indicator — so a manifest read from the main
        # checkout beside a sentinel read from the mount is the same one-surface-two-trees
        # defect the anchor exists to close. The no-task fallback is still the recorded
        # `state.project`; what `live_stories_root` adds is the mapping `_do_rearm`
        # writes through (`project_root=self.project`), so after a project move the
        # manifest is read from the tree the re-arm clears the sentinel in, not from
        # the launch-time spelling — absent once that tree is gone, stale while it stays.
        root = runs.live_stories_root(state.tasks.get(key), state, self.project)
        try:
            folder = stories.resolve_spec_folder(root, state.spec_folder)
            entry = stories.load_stories(folder).get(key)
        except stories.StoriesError:
            return "", ""
        return (entry.title, entry.description) if entry else ("", "")

    def _ticket_context(self, state: RunState, key: str) -> tuple[str, str]:
        """(title, description) for a tickets-mode key, from state.json and the
        plan's frontmatter only. This renders on the UI thread, so it never asks
        `tickets.py`: a key with no recorded task (a pick-time pause, an epic slug)
        has no title here. The description names the ref, the epic and the plan's
        live status, which says `unreadable` when the plan cannot be read."""
        task = state.tasks.get(key)
        if task is None or task.ticket is None:
            return "", ""
        binding = task.ticket
        plan = runs.live_spec_path(task, state, self.project) if task.spec_file else None
        if plan is None:
            plan = Path(binding.plan) if binding.plan else None
        try:
            fm = frontmatter.read_frontmatter(plan) if plan is not None else {}
        except OSError:
            fm = None
        title = binding.title or str((fm or {}).get("title") or "")
        status = "unreadable" if fm is None else frontmatter.status_of(fm) or "no status"
        epic = binding.epic_slug or "no epic"
        return title, f"ticket {binding.ref} · {epic} · plan {status}"

    def _sentinel_kind(self, state: RunState, key: str) -> str:
        if not worksource.resumed_traits_for(state.source).sentinels or not state.spec_folder:
            return ""
        # Anchored on the tree the RUN owns, for the same reason `_paused_spec` is: the
        # sentinel the engine wrote lives in the unit's mount under isolation
        # (`stories_engine._stories_folder` IS the worktree during a driven story),
        # while the main checkout carries the same layout and holds a stale twin or
        # nothing. Both values feed ONE `EscalationModal` — the spec text through
        # `_blocking_condition`, this through `sentinel_kind` — so anchoring them on
        # different trees let a single modal disagree with itself and rendered a
        # pre-planning sentinel wedge as an ordinary escalation.
        #
        # `live_stories_root`, not `task_spec_root`: the folder is located from the
        # workspace root, and the latter's out-of-mount arm answers a confinement
        # question about `spec_file` that would send this read to the main checkout
        # while `_stories_folder` stayed on the mount. It also takes `None`, so the
        # no-task fallback is not re-spelled here. And "live", for the same reason
        # `_paused_spec` goes through `live_spec_path`: the re-arm clears the sentinel
        # under `self.project`, so a scan anchored on the recorded `state.project`
        # misses it after a project move (or keeps showing a cleared twin). A mount is
        # spelled under the run dir INSIDE the project (`RUNS_DIR` is `.bmad-loop/runs`)
        # and therefore rebases too — which is why `live_stories_root` probes the moved
        # mount before falling back; the recorded spelling's own existence probe fails
        # after the move and would drop this read onto the main checkout's stale twin.
        root = runs.live_stories_root(state.tasks.get(key), state, self.project)
        # resolve_story_spec globs + reads frontmatter; a file removed mid-scan (a
        # re-arm clearing the sentinel while the viewer refreshes) can raise OSError.
        # Degrade to "" rather than let a race-window read crash the render.
        try:
            folder = stories.resolve_spec_folder(root, state.spec_folder)
            st = stories.resolve_story_spec(folder, key)
        except OSError:
            return ""
        return st.sentinel_kind if st.kind == stories.KIND_SENTINEL else ""

    @staticmethod
    def _blocking_condition(spec_text: str) -> str:
        """The `## Auto Run Result` block a blocked spec records its halt in."""
        idx = spec_text.find("## Auto Run Result")
        return spec_text[idx:].strip() if idx != -1 else ""

    def _commit_subject(self, sha: str) -> str:
        # Through the chokepoint (#390): a timeout or failed spawn arrives as
        # GitError/GitSpawnError instead of the raw subprocess pair, and taking
        # bytes closes the strict-decode hole — text=True raised
        # UnicodeDecodeError (a ValueError, caught by neither arm of the old
        # guard) on a subject undecodable in the run's codec, crashing the
        # checkpoint modal. Subject bytes are git's logOutputEncoding (UTF-8
        # unless configured); replace so an odd byte degrades one label,
        # never raises mid-render.
        # timeout_s=5 keeps the pre-#390 deadline: this runs on the event loop
        # (the checkpoint modal's build path), so a stalled git must surface as
        # a missing subject in seconds, not a 120s frozen UI.
        try:
            proc = verify.git_bytes(self.project, "log", "-1", "--format=%s", sha, timeout_s=5)
        except verify.GitError:
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout.decode("utf-8", errors="replace").strip()

    # ------------------------------------------------------ stop / delete / archive

    def _selected_run_dir(self) -> tuple[str, Path] | None:
        run_id = self._dashboard.selected_run_id
        if run_id is None:
            self.notify("no run selected", severity="warning")
            return None
        return run_id, self.project / RUNS_DIR / run_id

    def action_stop_run(self) -> None:
        if self._mux_missing():
            return
        selected = self._selected_run_dir()
        if selected is None:
            return
        run_id, run_dir = selected
        if not data.liveness(run_dir) == "alive":
            self.notify(f"run {run_id} is not live", severity="warning")
            return

        def done(ok: bool | None) -> None:
            if ok:
                self._stop_run_worker(run_id, run_dir)

        self.push_screen(
            ConfirmModal("stop run", f"stop run {run_id}?", confirm_label="stop"), done
        )

    @work(thread=True, group="lifecycle")
    def _stop_run_worker(self, run_id: str, run_dir: Path) -> None:
        try:
            runs.stop_run(run_dir)
        except (OSError, StopRunError, ProcessHostError) as e:
            self.call_from_thread(self.notify, f"stop failed: {e}", severity="error")
            return
        # A backstop kill the shared-registry ownership gate refused leaves the
        # session standing and warns on stderr, which Textual swallows.
        for refusal in runs.drain_refused_kills():
            self.call_from_thread(
                self.notify,
                f"session not removed: {refusal}",
                severity="warning",
                markup=False,
            )
        try:
            left = launch.kill_ctl_window(self.project, run_id)
        except (OSError, MultiplexerError, UnicodeError) as e:
            # The engine is stopped; only the ctl-window half failed — its listing
            # could not be read, or the window survived the kill (#750). A plain
            # "stopped" would claim that window is gone.
            self.call_from_thread(
                self.notify,
                f"run {run_id} stopped, but its control window may still be running: {e}",
                severity="warning",
                timeout=15,
            )
            return
        if left:
            # The engine stopped, but a ctl window under its name may still be
            # running — even when another one was closed: a plain "stopped"
            # would hide that (#750).
            self.call_from_thread(
                self.notify,
                f"run {run_id} stopped, but a control window under its name was not closed: "
                f"{launch.unproven_ctl_window_notice(self.project, run_id, left)}",
                severity="warning",
                timeout=15,
            )
            return
        self.call_from_thread(self.notify, f"run {run_id} stopped")

    def action_graceful_stop_run(self) -> None:
        """Ask the selected live run to stop *gracefully*: finish the in-flight item
        (story dev/review/commit, or a sweep bundle through commit), then finalize
        cleanly and stop — resumable, unlike the hard stop `x` delivers, which
        abandons the in-flight item.

        Deliberately no `_mux_missing` gate: unlike `x` (which kills the agent
        window) this touches no multiplexer — the request rides the same control
        file a hard stop uses, in its graceful mode, read by the engine at item
        boundaries — so it must work even with the backend down. The liveness gate is also deliberately looser than `x`'s: it rejects
        only a *provably dead* engine, so an unverifiable (`unknown`) pid — a win32
        access-denied pid, a psmux backend, a run on another host — still lodges the
        request, matching `runs.request_graceful_stop`'s `requested-unverifiable`
        path (the request stands and fires if an engine is in fact running)."""
        selected = self._selected_run_dir()
        if selected is None:
            return
        run_id, run_dir = selected
        if data.liveness(run_dir) == "dead":
            self.notify(f"run {run_id} is not live", severity="warning")
            return

        def done(ok: bool | None) -> None:
            if ok:
                self._graceful_stop_worker(run_id, run_dir)

        self.push_screen(
            ConfirmModal(
                "graceful stop",
                f"stop run {run_id} after its in-flight work finishes?\n"
                "the in-flight story/bundle completes through commit; a parallel run "
                "admits nothing new, lets its running worker runs settle and lands what "
                "it can (a worker that pauses or fails leaves the run paused instead). "
                "then the run finalizes and stops (resumable). `x` instead abandons "
                "in-flight work (a live parent stops its worker runs).",
                confirm_label="graceful stop",
            ),
            done,
        )

    @work(thread=True, group="lifecycle")
    def _graceful_stop_worker(self, run_id: str, run_dir: Path) -> None:
        # The TUI is an observer: it only writes the control file via the runs
        # helper (atomic tmp + replace) — it never signals the engine, shells out,
        # or writes the journal. request_graceful_stop returns a status token to
        # message on; every UI update from this thread marshals through
        # call_from_thread (worker threads must not touch widgets directly).
        try:
            outcome = runs.request_graceful_stop(run_dir)
        except runs.GracefulStopError as e:
            self.call_from_thread(self.notify, str(e), severity="error")
            return
        except OSError as e:
            # Mirrors the CLI's `stop --graceful` arm: the lodge does not roll
            # back a failed write (see _create_stop_request), so a part-way
            # failure can leave a graceful request standing — and a confined
            # refusal (`UnconfinedWriteError`, #593) wrote nothing at all. Either
            # way the worker must not raise: Textual workers default to
            # exit_on_error=True, so an uncaught OSError here would take the
            # whole dashboard down instead of reporting the refusal.
            self.call_from_thread(
                self.notify,
                f"run {run_id}: stop request could not be written ({e}) — a graceful "
                f"request may still be pending; check `bmad-loop status {run_id}` and "
                f"use `bmad-loop stop {run_id} --cancel-graceful` to withdraw it",
                severity="error",
            )
            return
        if outcome == "already-pending":
            # Mode-neutral: the pending request may be a hard one, and this token
            # cannot tell (#319) — same wording as the CLI's `stop --graceful`.
            self.call_from_thread(self.notify, f"run {run_id} already has a stop request pending")
            return
        if outcome == "requested-unverifiable":
            self.call_from_thread(
                self.notify,
                f"run {run_id}: could not confirm a live engine (unverifiable pid) — "
                "the request stands and fires if one is running",
                severity="warning",
            )
            return
        # Same wording as the CLI's `stop --graceful`: a parallel coordinator
        # finishes its running worker runs, not one "current item". The request
        # stands either way; an unreadable state.json only loses the detail, and
        # the toast says so (wording that holds for either kind of run).
        unreadable = False
        try:
            state = load_state(run_dir)
        except (OSError, KeyError, ValueError) as e:
            after = f"its in-flight work finishes (state unreadable: {e})"
            unreadable = True
        else:
            if state.is_coordinator():
                in_flight = ", ".join(state.in_flight_keys()) or "none"
                after = f"its in-flight work finishes (in flight: {in_flight})"
            else:
                after = "the current item completes"
        self.call_from_thread(
            self.notify,
            f"graceful stop requested — run {run_id} will stop after {after}; "
            f"continue later with `bmad-loop resume {run_id}`",
            severity="warning" if unreadable else "information",
        )

    def action_delete_run(self) -> None:
        selected = self._selected_run_dir()
        if selected is None:
            return
        run_id, run_dir = selected
        # 'unknown' (a live-but-unreadable pid) does not block cleanup — see the
        # deliberate runs.engine_alive invariant — but the irreversible confirm
        # must not imply the run is safely dead, so it says so.
        live = data.liveness(run_dir)
        if live == "alive":
            self.notify(f"run {run_id} is live — stop it first", severity="warning")
            return
        warning = "this cannot be undone"
        if live == "unknown":
            warning = f"engine may still be live (unverifiable pid) — {warning}"

        def done(ok: bool | None) -> None:
            if ok:
                self._delete_run_worker(run_id, run_dir)

        self.push_screen(
            ConfirmModal(
                "delete run",
                f"permanently delete run {run_id}?",
                confirm_label="delete",
                warning=warning,
            ),
            done,
        )

    @work(thread=True, group="lifecycle")
    def _delete_run_worker(self, run_id: str, run_dir: Path) -> None:
        guard_notes: list[str] = []
        try:
            runs.delete_run(self.project, run_dir, warn=guard_notes.append)
        except (
            OSError,
            runs.StateRootError,
            runs.LiveEngineError,
            runs.LiveSessionError,
            runs.HeldSweepClosesError,
            runs.RunHeldError,
        ) as e:
            # The modal's liveness sample is advisory. Surface authoritative
            # lifecycle refusals and lock/removal failures here rather than letting
            # them kill the worker thread or forgetting a run that still exists.
            self._notify_guard_notes(guard_notes)
            self.call_from_thread(self.notify, f"delete failed: {e}", severity="error")
            return
        self._notify_guard_notes(guard_notes)
        self.call_from_thread(self._dashboard.forget_run, run_id)
        self.call_from_thread(self.notify, f"run {run_id} deleted")

    def action_archive_run(self) -> None:
        selected = self._selected_run_dir()
        if selected is None:
            return
        run_id, run_dir = selected
        live = data.liveness(run_dir)
        if live == "alive":
            self.notify(f"run {run_id} is live — stop it first", severity="warning")
            return

        def done(ok: bool | None) -> None:
            if ok:
                self._archive_run_worker(run_id, run_dir)

        self.push_screen(
            ConfirmModal(
                "archive run",
                f"archive run {run_id} to .bmad-loop/archive?",
                confirm_label="archive",
                warning=(
                    "engine may still be live (unverifiable pid)" if live == "unknown" else None
                ),
            ),
            done,
        )

    @work(thread=True, group="lifecycle")
    def _archive_run_worker(self, run_id: str, run_dir: Path) -> None:
        guard_notes: list[str] = []
        try:
            dest = runs.archive_run(self.project, run_dir, warn=guard_notes.append)
        except (
            OSError,
            runs.StateRootError,
            runs.LiveEngineError,
            runs.LiveSessionError,
            runs.HeldSweepClosesError,
            runs.RunHeldError,
        ) as e:
            # Same worker boundary as delete: report the authoritative transaction,
            # not the earlier modal sample.
            self._notify_guard_notes(guard_notes)
            self.call_from_thread(self.notify, f"archive failed: {e}", severity="error")
            return
        self._notify_guard_notes(guard_notes)
        self.call_from_thread(self._dashboard.forget_run, run_id)
        self.call_from_thread(self.notify, f"run {run_id} archived to {dest}")

    def _notify_guard_notes(self, notes: list[str]) -> None:
        # The #419 session guard's "could not ask the multiplexer" degrade
        # (DW-466), and delete_run's stale-worktree prune fault (DW-538). Their
        # default channel is stderr, which Textual captures for the
        # app's whole run (see run_tui), so the workers hand delete_run /
        # archive_run a sink and toast what it collected — after the call, never
        # from inside it, which holds the run's state lock. Shown whether or not
        # the removal then succeeded: the guard's verdict was unasked either way.
        for note in notes:
            self.call_from_thread(self.notify, note, severity="warning")

    def action_cleanup_sessions(self) -> None:
        if not launch.mux_available():
            # No multiplexer: nothing to prune, but a project with recorded
            # control windows or live runs must hear that its cleanup could not
            # look, not just that the backend is missing (#864).
            self._unavailable_cleanup_worker()
            return

        def done(ok: bool | None) -> None:
            if ok:
                self._cleanup_sessions_worker()

        self.push_screen(
            ConfirmModal(
                "cleanup sessions",
                "remove tmux sessions/windows for finished & stopped runs?",
                confirm_label="cleanup",
            ),
            done,
        )

    @work(thread=True, group="lifecycle")
    def _unavailable_cleanup_worker(self) -> None:
        """The cleanup worker's two scan-failure toasts, for a backend that is
        unavailable before the cleanup starts; the old backend-missing toast
        when neither scan reports. A worker, not the foreground: the evidence
        scans read run dirs every coding session can write (an engine.pid may
        be a FIFO), so a stuck read must not freeze the dashboard.

        A misconfigured process host (ProcessHostError) is a scan that could
        not run, reported like one: an escape from a worker thread would take
        the whole dashboard down."""
        errors: list[str] = []
        try:
            session_error = runs.session_scan_error(self.project)
        except ProcessHostError as e:
            session_error = str(e)
        if session_error is not None:
            errors.append(f"session prune failed: {session_error}")
        try:
            launch.prunable_ctl_windows(self.project)
        except (MultiplexerError, UnicodeError, ProcessHostError) as e:
            errors.append(f"ctl window prune failed: {e}")
        for message in errors:
            self.call_from_thread(self.notify, message, severity="error", markup=False)
        if not errors:
            self.call_from_thread(
                self.notify,
                "multiplexer backend unavailable — launch/attach disabled",
                severity="error",
            )

    @work(thread=True, group="lifecycle")
    def _cleanup_sessions_worker(self) -> None:
        # killed and unknown come from prune_sessions' single partition sample,
        # so the warning below only ever names sessions that were actually pruned.
        #
        # Guarded for the same reason as the ctl-window arm below, with the
        # opposite conclusion. This half is raiser-side too — the psmux backend
        # refuses a registry root that would fail its pre-spawn absoluteness gate,
        # and that raise is thrown before the tolerant listing wrapper can degrade
        # it — and an escape from a worker thread takes the whole dashboard down
        # (Textual's exit_on_error). Every CLI surface turns that same raise into
        # one named error through main()'s backstop; a worker thread has none.
        # But nothing has been killed yet, so there is no completed work to
        # protect: toast and stop, rather than carry on reporting a sweep that
        # never ran.
        try:
            killed, _live, unknown = runs.prune_sessions(self.project)
        except (MultiplexerError, UnicodeError) as e:
            self.call_from_thread(self.notify, f"session prune failed: {e}", severity="error")
            return
        # The cli cleanup's sessions.scan_error, as a toast: an unavailable
        # backend reads as no sessions, which is not clean while a run of this
        # project is or may be alive (#864). The ctl-window arm below reports its own.
        # A misconfigured process host is a scan that could not run, as in
        # _unavailable_cleanup_worker: an escape here takes the dashboard down.
        try:
            sessions_scan_error = runs.session_scan_error(self.project)
        except ProcessHostError as e:
            sessions_scan_error = str(e)
        if sessions_scan_error is not None:
            self.call_from_thread(
                self.notify,
                f"session prune failed: {sessions_scan_error}",
                severity="error",
                markup=False,
            )
        # prune_ctl_windows probes has_session on the shared ctl session, a
        # raiser-side call; on a worker thread the toast must be marshalled, and
        # notify() must not be called directly (see _mux_guarded — foreground only).
        try:
            windows, survived, unverifiable, undetermined = launch.prune_ctl_windows(self.project)
        except (MultiplexerError, UnicodeError, ProcessHostError) as e:
            # UnicodeError: a strict-POSIX decode fault from a scan probe that
            # does not normalize it to the seam type (#380) — the cli cleanup
            # arm's twin; an escape here kills the worker thread instead.
            # ProcessHostError: the evidence gate reads engine liveness (#864).
            # prune_sessions already killed the agent sessions above; surface the
            # ctl-window failure but keep reporting that completed work (and the
            # unknown-pid warning) rather than swallowing it on an early return.
            # Named: a bare transport message next to a "removed N session(s), 0
            # window(s)" toast reads as a successful window sweep.
            self.call_from_thread(
                self.notify, f"ctl window prune failed: {e}", severity="error", markup=False
            )
            windows, survived, unverifiable, undetermined = [], [], [], []
        # The cli cleanup arm's stderr line, as a toast (#876).
        for name, reason in undetermined:
            self.call_from_thread(
                self.notify,
                f"ctl window {name} left open: cannot tell whether its command still "
                f"runs ({reason})",
                severity="warning",
                markup=False,
            )
        # A kill the shared-registry ownership gate refused is left out of the
        # count below and warned on stderr, which Textual swallows: say it here.
        for refusal in runs.drain_refused_kills():
            self.call_from_thread(
                self.notify,
                f"session not removed: {refusal}",
                severity="warning",
                markup=False,
            )
        if unknown:
            self.call_from_thread(
                self.notify,
                f"{len(unknown)} pruned session(s) had an unverifiable engine pid "
                f"(may still be live): {', '.join(sorted(unknown))}",
                severity="warning",
            )
        # The cli cleanup arm's stderr line, as a toast: the removal count below
        # excludes sessions the migration pass declined to claim in a legacy
        # registry, and a count that quietly excludes them reads as "all clean".
        # Read after the prune, so it describes what is left standing. Silent on
        # every platform without a registry namespace.
        # One toast per registry, naming it: there is more than one legacy
        # registry (psmux's default, and any root this process displaced), and
        # the operator's next action is to open the one holding these.
        ctl_faults: list[str] = []
        leftovers, unverified, superseded = runs.legacy_registry_leftovers(
            self.project, on_primary_fault=ctl_faults.append
        )
        # Named on its own (#917), never in a "left in <registry> (not migrated)"
        # toast: it stands in this project's own registry, no legacy one. No
        # ownership claim either way: a run with that id may own the name
        # (#915), and the docs say how to tell.
        for name in superseded:
            self.call_from_thread(
                self.notify,
                f"pre-upgrade control session {name} is still running in this "
                "project's registry, unless a run with that id owns it — see "
                "docs/multiplexer-backends.md before removing it",
                severity="warning",
                markup=False,
            )
        # This project's own registry is no legacy one (#915): its scan for a
        # pre-upgrade control session gets its own wording.
        for line in ctl_faults:
            self.call_from_thread(
                self.notify,
                f"could not check this project's registry for a pre-upgrade control "
                f"session: {line}",
                severity="warning",
                markup=False,
            )
        # DW-469: a registry that could not be asked is not one holding nothing.
        for line in unverified:
            self.call_from_thread(
                self.notify,
                f"legacy registry not checked for sessions left behind: {line}",
                severity="warning",
                markup=False,
            )
        for registry, names in leftovers.items():
            if runs.foreign_registry_root(registry, self.project):
                self.call_from_thread(
                    self.notify,
                    f"{len(names)} session(s) left in {registry} ({runs.FOREIGN_REGISTRY}): "
                    f"{', '.join(names)} — {runs.FOREIGN_REGISTRY_HINT}",
                    severity="warning",
                    markup=False,
                )
                continue
            self.call_from_thread(
                self.notify,
                f"{len(names)} session(s) left in {registry} (not migrated): "
                f"{', '.join(names)} — see docs/multiplexer-backends.md before "
                "removing any of them",
                severity="warning",
            )
        # A kill that did not verifiably land gets its own toast rather than a
        # silent subtraction from the count below (#435) — the count now reports
        # only verified removals, so without this the windows would just vanish
        # from the report. Kept apart because they are different claims: one is
        # positive evidence the window is still there, the other is the absence
        # of any evidence at all. Both are retried by the next cleanup.
        if survived:
            self.call_from_thread(
                self.notify,
                f"{len(survived)} ctl window(s) still open after the kill: {', '.join(survived)}",
                severity="warning",
            )
        if unverifiable:
            self.call_from_thread(
                self.notify,
                f"{len(unverifiable)} ctl window(s) kill attempted, outcome unverifiable: "
                f"{', '.join(unverifiable)}",
                severity="warning",
            )
        self.call_from_thread(
            self.notify,
            f"removed {len(killed)} session(s), {len(windows)} window(s)",
        )

    def action_validate(self) -> None:
        self._show_validate()

    @work(thread=True, exclusive=True, group="captured")
    def _show_validate(self) -> None:
        """Preflight in a findings modal, degrading to the text one (#210).

        A sibling of _show_captured rather than a change to it: that worker still
        serves the two dry runs, which have no document to parse.

        The transport is the subprocess and `--json`, not documents.py's builders
        in-process, which its module docstring otherwise asks a non-CLI frontend
        to prefer. Knowing exception: cmd_validate imports third-party mux entry
        points and probes httpx, so the subprocess quarantines a broken plugin's
        import side effects and leaves the TUI's own lru_cached mux selection
        undisturbed. Extracting an in-process builder is a follow-up.

        The body is guarded because @work(thread=True) defaults to
        exit_on_error=True: a JSONDecodeError or a KeyError escaping here would
        take the whole app down, not just this modal. exit_on_error=False is not
        the fix — that trades the crash for pressing `v` and nothing happening.

        The degrade **re-runs validate in text mode** rather than showing the
        captured JSON. Dumping the document would withhold a perfectly good human
        rendering at the exact moment the structural one failed, and hand the
        reader a wall of `{"schema_version": ...}` instead. One sub-second
        subprocess on a path that should never fire buys a degrade that is
        byte-for-byte the pre-#210 behavior.

        That re-run goes through _run_captured_guarded rather than calling
        run_captured directly: the except above does not cover it, and the two
        legs spawn the same subprocess, so a failure to spawn at all is not a
        JSON-leg failure a text re-run recovers from — it is the same failure
        twice, the second one escaping into exit_on_error.
        """
        tail = ["validate", "--project", str(self.project)]
        try:
            _rc, out, _err = launch.run_captured_streams([*tail, "--json"])
            doc = widgets.validate_document(out)
        except Exception:  # a JSON-leg failure degrades, never kills the app
            doc = None
        if doc is None:
            rc, merged = self._run_captured_guarded(tail)
            screen = TextOutputModal("validate", rc, merged)
        else:
            screen = ValidateFindingsModal(doc)
        self.call_from_thread(self.push_screen, screen)

    def _run_captured_guarded(self, tail: list[str]) -> tuple[int, str]:
        """run_captured, with a failure to spawn rendered as output, not raised.

        Every caller is a @work(thread=True) body, and that decorator defaults to
        exit_on_error=True: an OSError out of subprocess.run — a deleted venv
        under sys.executable, EAGAIN off a loaded process table — would escape
        the worker and take the whole app down rather than this one modal.

        The reason goes in the body rather than a notify() because the modal is
        already opening; a blank panel over an `exit 1` header would say only
        that something went wrong. The header carries which command it was, so
        the body does not repeat it.
        """
        try:
            return launch.run_captured(tail)
        except Exception as exc:  # a failed spawn is a modal, not a crash
            return 1, f"could not run: {exc}"

    @work(thread=True, exclusive=True, group="captured")
    def _show_captured(self, title: str, tail: list[str]) -> None:
        rc, out = self._run_captured_guarded(tail)
        self.call_from_thread(self.push_screen, TextOutputModal(title, rc, out))

    def action_settings(self) -> None:
        if isinstance(self.screen, SettingsScreen):
            return
        try:
            doc = PolicyDoc.load(self.project / POLICY_FILE)
        except ParseError as e:
            self.notify(f"policy.toml is not valid TOML: {e}", severity="error")
            return
        self.push_screen(SettingsScreen(self.project, doc))


def run_tui(project: Path) -> int:
    # Trip the once-per-process forced-backend warning while stderr is still the
    # real terminal: Textual captures sys.stderr for the app's whole run, so a
    # first firing inside the app (any observer gate) would consume the single
    # emission invisibly. Selection errors stay loud at their real call sites.
    try:
        mux_usable()
    except MultiplexerError:
        pass
    app = BmadLoopApp(project)
    # Launch warnings (the #731 state-root check) would print into the stderr
    # Textual captures, so they toast instead — for the app's run only.
    launch.warn_sink = lambda message: app.notify(
        message, severity="warning", timeout=30, markup=False
    )
    try:
        # The bare-env warning fired once already, in `_configure_mux`'s backend
        # probe, onto the screen Textual is about to hide, and its latch is spent.
        # Said again here, through the sink, and only when psmux is the selected
        # backend: on any other transport the switch means nothing.
        from ..adapters.psmux_backend import PsmuxMultiplexer, bare_env_warning

        try:
            selected = get_multiplexer()
        except MultiplexerError:
            selected = None
        if isinstance(selected, PsmuxMultiplexer) and (bare := bare_env_warning(os.environ)):
            launch._warn_once("psmux-bare-env", bare)
        app.run()
    finally:
        launch.warn_sink = None
    return 0
