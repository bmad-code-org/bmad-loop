"""Engine variant for "tickets mode" — dispatch from a BMAD v7 initiative ticket
tree (``[stories] source = "tickets"``).

``TicketsEngine`` picks from the active initiative through the project's
``tickets.py`` (:class:`~bmad_loop.tickets_source.TicketsWorkSource`, whose pure
:func:`~bmad_loop.tickets_source.decide_pick` holds the selection rules). The tree
is reached only through a :class:`~bmad_loop.tickettree.TicketTreeLike`, which
``ticket_tree_factory`` builds from ``(project_root, pinned_initiative)`` (and a
child ``folder``) — the
real :class:`~bmad_loop.tickettree.TicketTree` by default, an in-memory fake in
tests. The tree is pinned to ``RunState.initiative``, so a resume never builds
another initiative's ticket; a chained run, which builds one child initiative of
the parent ``RunState.parent_initiative``, pins the parent and reads the child
through its folder (:func:`~bmad_loop.runs.tree_pin`, re-exported here); its paths
must be re-rooted on the child (:func:`~bmad_loop.runs.paths_for_state`), and
parent-rooted ones are refused at construction.

The unit key is the ticket ref (``E.M``); every unit's epic is 0 and the epic
lifecycle is keyed by slug here, not by the base engine's numbered epics.

Pick-time pauses (``_halt_pick``), all raised before a ticket is recorded in
``state.tasks`` unless noted, so a resume re-picks it and re-reads the tree:

* a hitl ticket → ``ticket-hitl``; a ticket that needs refining → ``ticket-refine``;
* a refined ``plan_checkpoint`` ticket whose story file no operator approved this
  run → ``plan-checkpoint``, its reason naming the story file;
* an epic awaiting closure, or held behind a rejected epic → ``epic-boundary``;
* a pin mismatch, a ``tickets.py`` fault, or only foreign / unexplained rows in
  the way → ``ticket-tree``;
* a blocked plan → an ESCALATED task at attempt 0 and ``escalation``
  (:meth:`~bmad_loop.checkpoints.CheckpointFlowMixin._pause_wedged`), the shape
  ``bmad-loop resolve`` acts on. Like a stories wedge it is re-derived from the
  tree every pick; an in-run escalation re-pauses before the pick instead.

A resume pauses at ``ticket-tree`` (``binding-moved``) before it drives an
in-flight unit whose binding went stale while the run was paused — its ref no
longer names its plan, or its verified plan is gone, as ``tickets.py move``
leaves it (:meth:`TicketsEngine._gate_stale_binding`); it never rebinds.

Rows the pick passed over are journaled once per process (``ticket-skipped``,
``ticket-foreign-active``).

Before a picked ticket is opened, a checkout-placed store whose initiative folder
holds uncommitted changes the run does not own pauses at ``ticket-tree``
(:meth:`TicketsEngine._gate_dirty_initiative`): the unit's commit stages the
whole tree.

With ``[scm] max_parallel > 1`` (worktree isolation, a branch per story, a non-ff
merge; never in a worker, replay or chained run) the run is a parallel
*coordinator* (:meth:`TicketsEngine._coordinate`): each admitted ticket is built
by its own worker run (`workerrun`, spawned through `coordinator_io`), and the
coordinator adopts each built unit and integrates it itself, in dispatch order,
through the integration lane. It admits on two paths: with nothing pending, the
sequential pick (epic-boundary gate, run end and every pick-time pause
included); with units pending and a slot free, the ready set
(:meth:`~bmad_loop.tickets_source.TicketsWorkSource.ready`), which holds a
ticket behind a pending prerequisite or of another epic. Epic boundaries, the
run-end retrospective and pick-time pauses are thereby met only at zero in
flight.

A coordinator never cancels a worker to pause: it *drains*
(``RunState.draining``). A worker run that paused, died or faulted (its
outcome unreadable or its unit's adoption refused), a pause the coordinator's
own lane raised while workers run, a graceful stop with work pending, or a
config-digest drift stops admission; running workers finish and are adopted,
the lane integrates what it can in dispatch order, then the run pauses once (at
``worker-drain`` naming each worker run and its remedy, or the lane's own pause
re-raised) or, for a stop, stops gracefully. A hard stop reaches every running
worker run (``coordinator_io.stop_worker_runs``) before the coordinator's own
session teardown. A resume clears the drain and re-adopts each worker run: a
live or unverifiable one is waited on, a finished one adopted, a never-composed
one spawned afresh, an escalated one left for ``bmad-loop resolve <worker>``,
one paused at an approval stage (a plan checkpoint, a spec approval) left for
the operator's own ``bmad-loop resume <worker>`` (resuming it is the approval),
a faulted one retried, any other resumed. The resume's replay pass leaves queued
BUILT units to the lane, so none lands ahead of its dispatch order, except the
lane's head whose landing is recorded (a merge cut short before its landing
phase was saved): the replay validates it against the target and finishes it
without its torn-down worktree, and the lane retires it. A resume
under a lowered ``max_parallel = 1`` still coordinates while the run holds
parallel units not yet landed (``TicketsEngine._settling``): it admits nothing
new, lands those units in dispatch order, then hands over to the sequential
pick loop. Under an ``[scm]`` config that cannot coordinate at all it
pauses at ``worker-drain`` instead of building past them.

Checkpoints follow upstream's contract through the checkpoint mixin. A refined
``plan_checkpoint`` ticket's story-file approval is the resume of its pick-time
pause (:func:`~bmad_loop.tickets_source.approve_paused_story_file`); an unrefined
one runs the two-leg plan checkpoint (:meth:`TicketsEngine._drive_story`) with no
interim commit; ``done_checkpoint`` is the mixin's ``_after_story``, fed by the
binding's flags and the next pick.

A picked ticket is dispatched as ``ticket <ref>`` on every leg
(:meth:`TicketsEngine._dev_prompt`, :meth:`TicketsEngine._review_prompt`), with
the dry-run's own invocation line (``thorough`` per ``[tickets]
thorough_review``, ``Halt after planning.`` on leg 1 of an unrefined plan
checkpoint). The read-back is pinned to the plan ``find`` named from attempt 1,
ends at ``built`` (dev) or ``built``/``done`` (review), and probes the
initiative folder for a no-plan fallback result. The dev and review gates are
``verify.verify_dev_tickets`` / ``verify.verify_review_tickets``: no sprint board,
and the orchestrator alone owns ``done``. The unit's commit carries
``Bmad-Ticket:`` and ``Bmad-Plan:`` trailers.

Where the ticket's terminal mark lands depends on the run's store topology. A
store tracked in the code checkout (T1) is marked inside the commit window, so the
plan rides the unit's commit. A shared store (T2–T4, T6: ``ProjectPaths.shared_store``)
cannot ride it, so the mark is latched on the task in the COMMITTING save
(``ticket_done_pending`` / ``ticket_park_pending``; ``ticket_commit_pending``
when ``mark_done = "never"`` leaves only the ``built`` plan to commit in a store
repository) and made once the code has landed: after ``finalize_commit`` in
place, after the merge-back under worktree isolation, or replayed on resume
before any pick. A failed mark pauses at ``ticket-tree``, latch kept.

A session (or, under ``[operator] on_review_demotion = "park"``, a review) that
parks the ticket at ``awaiting-operator`` keeps the base park verification; the
commit window then marks the plan ``blocked`` with an ``awaiting operator: ``
reason instead of ``done``, and ``bmad-loop confirm`` later marks it through the
same chokepoint. A code rollback re-arms the bound plan (``ready-for-dev``, or a
frontmatter-only plan deleted), and the recovery flow restores and re-routes a
plan only through the ticket tree, confined to the store root.

The epic boundary is checked before every pick and at run end
(:meth:`TicketsEngine._ticket_epic_boundary_check`), keyed by slug: an open epic
whose tickets are all ``built``/``done``/``dropped`` and of which this run
committed one gets its retrospective (``gates.retrospective = "auto"``:
``/bmad-retrospective -H <slug>``, verified on disk and committed alone), its
closure recorded in ``RunState.ticket_epic_closures`` and a pause at
``epic-boundary`` for a person to close it with bmad-agent-po — bmad-loop never
writes the epic file. A ``rejected`` verdict pauses every later pick while the
epic stays open; any other pauses once. A ``--story`` run admits no epic, so it
finishes past the epic its ticket finished.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import stat
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, NoReturn, Protocol

from . import (
    deferredwork,
    envvars,
    gates,
    runs,
    skill_locate,
    ticketlayout,
    ticketstore,
    verify,
    workerrun,
)
from .adapters.base import SessionResult, SpecSnapshot
from .checkpoints import CheckpointFlags, CheckpointFlowMixin
from .coordinator import (
    APPROVAL_STAGES,
    HOLD_DRAINING,
    HOLD_MAX_STORIES,
    HOLD_PICK_HALT,
    HOLD_PICK_PAUSE,
    HOLD_POLICY_DRIFT,
    Drain,
    LanePause,
    WorkerRecord,
    coordination_config_ok,
    drain_pause,
    drain_usage_facts,
    free_slot,
    merge_drain,
    pending_integration_keys,
    settle_after_lane,
    stranded_parallel_reason,
    unsettled_parallel_units,
    worker_state_from_observation,
)
from .coordinator_io import (
    ProcessWorkerSpawner,
    WorkerAdoptionError,
    WorkerHandle,
    WorkerSpawner,
    WorkerSpawnRequest,
    adopt_worker_unit,
    composed_worker_engine,
    fence_worker_launch,
    republish_worker_outcome,
    stop_worker_runs,
    worker_liveness,
    worker_log_path,
)
from .engine import (
    RETRO_SKILL,
    RETRO_VERDICT_UNKNOWN,
    RETRO_VERDICTS,
    USAGE_RELAUNCH_RESUME,
    Engine,
    RunPaused,
    RunStopped,
    SpecStatusWriteRefused,
    SpecWriteReason,
    _retro_auto_prompt,
)
from .escalation import (
    USAGE_LIMIT_REASON_PREFIX,
    UsageLimitPause,
    noncompletion_verdict,
    resume_skipped_escalation_keys,
)
from .frontmatter import frontmatter_fault, is_frontmatter_only, parse_frontmatter, status_of
from .journal import load_state
from .model import (
    PAUSE_EPIC_BOUNDARY,
    PAUSE_ESCALATION,
    PAUSE_SPEC_APPROVAL,
    PAUSE_STORY_GATE,
    PAUSE_TICKET_TREE,
    PAUSE_WORKER_DRAIN,
    Phase,
    RunState,
    StoryTask,
    TicketBinding,
    VerifyOutcome,
    result_mapping,
)
from .recovery_flow import OwnedPlanRefused, OwnedPlanWriter
from .runs import (
    graceful_stop_requested,
    live_store_topology,
    rebase_recorded_project_path,
    tree_pin,
)
from .statemachine import OPERATOR_PARK_PREFIX, PlanWriteReason, advance
from .ticketmodel import FindResult, StatusView, TicketRow
from .tickets_source import (
    BOUNDARY_ACK,
    BOUNDARY_PAUSE,
    BOUNDARY_REJECTED,
    BOUNDARY_RETRO,
    CLOSURE_REJECTED,
    HALT_BINDING_MOVED,
    HALT_BLOCKED_PLAN,
    HALT_DIRTY_INITIATIVE,
    HALT_EPIC_CLOSURE,
    HALT_EPIC_REJECTED,
    HALT_HITL,
    HALT_IGNORED_PLAN,
    HALT_PLAN_CHECKPOINT,
    HALT_REFINE,
    NOTE_FOREIGN_ACTIVE,
    RISK_HIGH,
    SKIP_EMPTY,
    SKIP_PARKED,
    Dispatch,
    EpicBoundary,
    Halt,
    PickNote,
    PickScope,
    Skip,
    TicketRef,
    TicketsWorkSource,
    committed_epics,
    dispatch_invocation,
    epic_boundary,
    path_overlaps,
    plan_planned,
    ticket_binding,
    wants_thorough,
)
from .tickettree import (
    TicketsError,
    TicketsNoMatch,
    TicketsV6KeyUnreadable,
    TicketTree,
    TicketTreeLike,
    V6KeyClaim,
    read_v6_key_entries,
)
from .worksource import SOURCE_TICKETS
from .worksource import Halt as WorkHalt
from .worksource import WorkRef, WorkSource


class TicketTreeFactory(Protocol):
    """Builds the run's tree from ``(project_root, pinned_initiative)``, and
    ``folder``: a parent initiative's child folder the tree reads and writes
    through, or None for the active initiative (see :func:`~bmad_loop.runs.tree_pin`)."""

    def __call__(
        self, project_root: Path, pinned_initiative: str | None, *, folder: Path | None = None
    ) -> TicketTreeLike: ...


def _pick_scope(state: RunState) -> PickScope:
    """The ``--epic``/``--story`` selector as ``run`` resolved it into state."""
    return PickScope(state.ticket_epic_filter, state.story_filter or "")


PLAN_WRITE_REASONS: Mapping[tuple[SpecWriteReason, str], PlanWriteReason] = {
    # a kept branch adopted as finished: the orchestrator's acceptance (built → done)
    ("adoption", verify.PLAN_DONE): "accept",
    # a repair leg re-opens the plan in place
    ("repair", "in-progress"): "repair",
    # a timed-out review's verified work lands at `built` ({in-progress, in-review}
    # → built); salvage never targets `done`, which stays the acceptance's
    ("salvage", verify.PLAN_BUILT): "salvage",
}
"""The engine status writes tickets mode makes, as ``(engine reason, target) →
plan-transition reason``; every other pair is refused
(:meth:`TicketsEngine._spec_status_write`)."""

PLAN_WRITTEN_PHASES: frozenset[Phase] = frozenset(
    {Phase.DEV_VERIFY, Phase.REVIEW_RUNNING, Phase.REVIEW_VERIFY, Phase.COMMITTING}
)
"""The phases of a unit whose dev leg has verified its plan on disk (with a
recorded ``spec_file``), so a resume finding that plan gone reads it as a stale
binding (:meth:`TicketsEngine._gate_stale_binding`)."""


@dataclass(frozen=True)
class _PlanUndo:
    """A plan's bytes before the commit window marked it (None: no file)."""

    plan: Path
    data: bytes | None


@dataclass(frozen=True)
class _PlanLeftMarked:
    """A plan that reads ``target``, not the ``before`` the COMMITTING save
    latched: marked since (e.g. by an interrupted commit window, an adoption, or a
    hand edit). No pre-image bytes survive to restore it."""

    plan: Path
    target: str
    before: str
    # Why HEAD could not be compared with the plan (:meth:`_head_carries`), else "".
    head_fault: str = ""


def _bytes_or_none(path: Path) -> bytes | None:
    """``path``'s bytes; None when it is absent or unreadable."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _same_file(a: Path, b: Path) -> bool:
    """Whether two paths name the same file once resolved; False when either
    cannot be resolved."""
    try:
        return a.resolve() == b.resolve()
    except (OSError, RuntimeError):
        return False


# A rolled-back attempt's plan re-routed to `ready-for-dev` (the recovery flow's
# plain route) or to a re-drive's resume status; nothing else moves it there.
_ROLLBACK_ROUTE_REASONS: Mapping[str, PlanWriteReason] = {
    "ready-for-dev": "rollback",
    "in-progress": "rearm",
    "in-review": "rearm",
}
# What a code rollback re-arms: a plan the attempt carried past `ready-for-dev`.
_REARMED_AFTER_ROLLBACK = frozenset({"in-progress", "in-review", "built"})


def _plan_state(plan: Path) -> tuple[str, str, str] | None:
    """``(status, blocked_reason, text)`` of the plan on disk, None when it is
    absent. Raises ``OSError``/``UnicodeDecodeError`` for one that cannot be
    read."""
    if not plan.exists():
        return None
    text = plan.read_text(encoding="utf-8-sig")
    fm = parse_frontmatter(text)
    reason = fm.get("blocked_reason")
    return status_of(fm), reason.strip() if isinstance(reason, str) else "", text


def operator_park_reason(actions: Iterable[str]) -> str:
    """The ``blocked_reason`` a ticket park carries: the operator-park prefix,
    then what the human owes, one action after another."""
    return OPERATOR_PARK_PREFIX + "; ".join(a.strip() for a in actions if a.strip())


_TRAILER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*: \S")


def _with_trailers(message: str, trailers: list[str]) -> str:
    """``message`` with ``trailers`` appended to its closing trailer block, or
    to a new one after a blank line when its last paragraph is prose. A
    one-paragraph message is its subject, never a trailer block."""
    body = message.rstrip()
    paragraphs = body.split("\n\n")
    last = paragraphs[-1].splitlines()
    if len(paragraphs) > 1 and last and all(_TRAILER_RE.match(line) for line in last):
        return body + "\n" + "\n".join(trailers)
    return body + "\n\n" + "\n".join(trailers)


def default_ticket_tree(
    project_root: Path, pinned_initiative: str | None, *, folder: Path | None = None
) -> TicketTreeLike:
    """The project's installed ``tickets.py``, pinned to ``pinned_initiative``;
    ``folder`` routes every read and write through a parent's child folder."""
    return TicketTree(project_root, pinned_initiative=pinned_initiative, folder=folder)


class _TicketPlanWriter:
    """The recovery flow's writer for a bound ticket plan
    (:class:`~bmad_loop.recovery_flow.OwnedPlanWriter`): the byte restore is
    ``TicketTree.restore_preimage`` and the lifecycle route is ``mark``, so a
    rolled-back plan never meets the recovery flow's own frontmatter writer."""

    def __init__(self, engine: TicketsEngine) -> None:
        self._engine = engine

    def owns(self, task: StoryTask, spec_path: Path) -> bool:
        plan = self._engine._bound_plan(task)
        return plan is not None and _same_file(spec_path, plan)

    def restore(self, task: StoryTask, spec_path: Path, data: bytes) -> None:
        del task
        engine = self._engine
        try:
            engine._workspace_ticket_tree().restore_preimage(spec_path, data, engine.journal)
        except (TicketsError, OSError) as e:
            raise OwnedPlanRefused(str(e)) from e

    def normalize(self, task: StoryTask, spec_path: Path, target_status: str) -> None:
        del spec_path
        self._engine._route_plan(task, target_status)


COORDINATOR_TICK_S: Final = 2.0
"""Seconds a parallel coordinator sleeps between ticks (`TicketsEngine._coordinate`)."""

_POLICY_DRIFT_REASON: Final = "policy or profiles changed mid-run (config digest mismatch)"
_GRANTS_DRIFT_REASON: Final = "plugin grants changed mid-run (grant digest mismatch)"


def _live_config_digest(project: Path) -> str:
    from .runsetup import live_config_digest

    return live_config_digest(project)


def _live_grants_digest(project: Path) -> str:
    """The grant store as a worker launched now would read it, digested."""
    from .plugins.grants import grants_digest
    from .plugins.store import load_grants

    return grants_digest(load_grants(project))


def _unreadable_outcome_detail(error: Exception) -> str:
    """A faulted worker's detail for an outcome file it cannot read. Every resume
    re-reads the same file, so the detail names the repair: once the file is gone
    the parent's resume treats the worker as one that never published, republishing
    the outcome from a finished BUILT/DEFERRED state (`republish_worker_outcome`)
    or resuming it (`_readopt_workers`)."""
    return (
        f"unreadable worker-outcome.json ({error}); delete that file and the parent's "
        "resume republishes it from the worker's finished state or resumes the worker"
    )


def _approval_spec_hint(worker_state: RunState, key: str) -> str:
    """`` (spec <path>)``: where the worker run paused at an approval stage keeps
    the spec to review (in its own worktree, resolved on its own mount), or ""
    when its task records none. A path that cannot be resolved says so instead:
    the hint only points the operator at what to review."""
    task = worker_state.tasks.get(key)
    if task is None or not task.spec_file:
        return ""
    try:
        return f" (spec {runs.task_spec_path(task, worker_state)})"
    except (OSError, ValueError) as e:
        return f" (its spec path cannot be resolved: {e})"


def _str_or_none(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


class TicketsEngine(CheckpointFlowMixin, Engine):
    def __init__(
        self,
        *args: Any,
        ticket_tree_factory: TicketTreeFactory | None = None,
        worker_spawner: WorkerSpawner | None = None,
        coordinator_sleep: Callable[[float], None] = time.sleep,
        digest_probe: Callable[[], str] | None = None,
        grants_probe: Callable[[], str] | None = None,
        **kwargs: Any,
    ):
        # `--epic`/`--story` select by epic slug and ticket ref here, not by the
        # sprint E-S grammar, so keep them out of the base's selector parse (the
        # source reads them from run state). Set before super().__init__, which
        # builds the source.
        kwargs["story_filter"] = None
        kwargs["epic_filter"] = None
        self._ticket_tree_factory = ticket_tree_factory or default_ticket_tree
        self._ticket_tree: TicketTreeLike | None = None
        # (kind, ref, why) already journaled — a pass-over is journaled once per
        # process, not on every pick that passes it again.
        self._noted: set[tuple[str, str, str]] = set()
        # ref -> binding resolved at pick time, attached when the task registers.
        self._picked: dict[str, TicketBinding] = {}
        # story key -> plan status its last review launched on (`_verify_review`).
        self._review_entered: dict[str, str] = {}
        # One gate check's `v6_key` claims snapshot, read on the first v6
        # story-key token the check meets and cleared around every check
        # (`_refuse_gated_story`), so `_gate_hits` and `_legacy_gate_tokens` read
        # one tree and a token cannot fall between them.
        self._gate_claims: tuple[V6KeyClaim, ...] | None = None
        # Whether this run has journaled `store-unversioned`; None until the
        # journal is first read for it (`_note_store_unversioned`).
        self._unversioned_noted: bool | None = None
        # A store no checkout carries is shared: every artifact dir under it stays
        # at the main checkout (`ProjectPaths.rebased`), and worktree mounts are
        # redirected to it. Read from the topology the run recorded at its start,
        # moved with a renamed project.
        state, paths = kwargs.get("state"), kwargs.get("paths")
        if state is not None and paths is not None:
            # a chained run's paths must be its child's (`runs.paths_for_state`):
            # parent-rooted ones raise here, before the base engine touches them
            tree_pin(state, paths)
        if state is not None and paths is not None and state.store_topology:
            kwargs["paths"] = ticketstore.with_shared_store(
                paths, live_store_topology(state, paths.project)
            )
        super().__init__(*args, **kwargs)
        # pin the mode so resume/resolve rebuild a TicketsEngine without policy.
        self.state.source = SOURCE_TICKETS
        # Parallel coordinator only (`_coordinating`): the worker-run seam, the
        # tick sleep, and the config-drift probe (a fresh digest of the on-disk
        # config, compared with the run's trusted one before each admission).
        self._worker_spawner: WorkerSpawner = worker_spawner or ProcessWorkerSpawner()
        self._coordinator_sleep = coordinator_sleep
        self._digest_probe: Callable[[], str] = digest_probe or (
            lambda: _live_config_digest(self.paths.project)
        )
        # ...and the plugin grant store's digest, compared with the set this run
        # stamped at launch or resume (`runs.read_trusted_grants_digest`).
        self._grants_probe: Callable[[], str] = grants_probe or (
            lambda: _live_grants_digest(self.paths.project)
        )
        # story key -> handle of a worker this process started (in memory only).
        self._worker_handles: dict[str, WorkerHandle] = {}
        # (ticket, hold reason) already journaled as `admission-held`.
        self._admission_noted: set[tuple[str, str]] = set()
        # Latched once the config digest drifted: nothing more is admitted.
        self._policy_drifted = False
        # What drifted, once `_policy_drifted` latched: the drain's pause reason.
        self._drift_reason = _POLICY_DRIFT_REASON
        # Set once `_resume_coordination` cleared any drain an earlier process
        # left: from then on `state.draining` is this process' own.
        self._coordination_resumed = False

    # ------------------------------------------------------------------ tree

    @property
    def store_topology(self) -> ticketstore.StoreTopology | None:
        """The ticket store the run recorded at its start, located on the live
        project (:func:`~bmad_loop.runs.live_store_topology`); None when it recorded
        none (no initiative to classify, or a run older than the record)."""
        recorded = live_store_topology(self.state, self.paths.project)
        return ticketstore.StoreTopology.from_dict(recorded) if recorded else None

    @property
    def ticket_tree(self) -> TicketTreeLike:
        """The run's tree, built once from the main checkout, the pin and, for a
        chained run, the child folder (:func:`~bmad_loop.runs.tree_pin`)."""
        if self._ticket_tree is None:
            pin, folder = tree_pin(self.state, self.paths)
            self._ticket_tree = self._ticket_tree_factory(self.paths.project, pin, folder=folder)
        return self._ticket_tree

    def _make_work_source(self) -> WorkSource:
        """The ticket-tree source. Every getter is live: the tree is built on the
        first pick, and approvals, closures, closure acknowledgements and the
        ``--epic``/``--story`` selector (resolved by ``run``) are read from run
        state each time."""
        return TicketsWorkSource(
            lambda: self.ticket_tree,
            lambda: self.state.ticket_story_approvals,
            lambda: self.state.ticket_epic_closures,
            lambda: _pick_scope(self.state),
            acked_get=lambda: self.state.ticket_epic_closure_acked,
        )

    @property
    def _tickets_source(self) -> TicketsWorkSource:
        source = self.source
        assert isinstance(source, TicketsWorkSource)
        return source

    # ----------------------------------------------------------- coordinator

    @property
    def _coordinating(self) -> bool:
        """Whether this run coordinates worker runs: ``max_parallel > 1``, or
        parallel units a resume found not landed yet (`_settling`), under
        worktree isolation, one branch per story and a non-ff merge
        (`coordination_config_ok`), in an ordinary run (not a worker, a replay or
        a chained child). Otherwise `_loop` is the sequential base loop."""
        scm = self.policy.scm
        return (
            (scm.max_parallel > 1 or self._settling)
            and coordination_config_ok(
                isolation=scm.isolation,
                branch_per=scm.branch_per,
                merge_strategy=scm.merge_strategy,
            )
            and self.state.worker_of is None
            and not self.state.replay_of
            and not self.state.parent_initiative
        )

    @property
    def _settling(self) -> bool:
        """``max_parallel`` is 1 now, but the run still holds parallel units
        (`unsettled_parallel_units`: a worker record not integrated, or a
        queued unit a worker run built) that only the coordinator can land: an
        operator lowered max_parallel before resuming a stopped or drained
        parallel run. The coordinator then adopts, settles and lands them in
        dispatch order and admits nothing new; once nothing is pending the
        sequential pick loop takes over (`_loop`)."""
        return self.policy.scm.max_parallel <= 1 and bool(self._unsettled_units())

    def _unsettled_units(self) -> list[str]:
        return unsettled_parallel_units(self.state.workers, self.state.integration_queue)

    def _loop(self) -> None:
        if not self._coordinating:
            self._refuse_stranded_units()
            self._clear_stale_drain()
            return super()._loop()
        if self._settling:
            self.journal.append("coordinator-settling", count=len(self._unsettled_units()))
        self._finish_inflight()
        self._clear_accept_baseline()
        if self._coordinate():
            self._pick_loop()

    def _refuse_stranded_units(self) -> None:
        """Pause instead of running sequentially over parallel units only a
        coordinator can land, when the ``[scm]`` config no longer allows one
        (`stranded_parallel_reason`). The resume and resolve refusals catch this
        before any write; this is the engine's own backstop."""
        if self.state.worker_of is not None or self.state.replay_of:
            return
        units = self._unsettled_units()
        if units:
            raise RunPaused(
                stranded_parallel_reason(self.state.run_id, units),
                PAUSE_WORKER_DRAIN,
                units[0],
            )

    def _clear_stale_drain(self) -> None:
        """Clear a drain persisted by an earlier coordinator whose units have all
        landed since (`drain-cleared`), so a sequential resume carries no
        leftover ``draining`` into status. A no-op for a run that never drained."""
        raw = self.state.draining
        if raw is not None:
            self.journal.append("drain-cleared", reason=Drain.from_dict(raw).reason)
            self.state.draining = None
            self._save()

    def _inflight_owned_elsewhere(self, task: StoryTask) -> bool:
        """A coordinator's placeholder for a unit a worker run still holds
        (running, paused, dead, stopped or faulted) is that worker's to finish,
        never `_finish_inflight`'s."""
        record = self.state.workers.get(task.story_key)
        return record is not None and record.get("state") not in (
            "built",
            "deferred",
            "integrated",
        )

    def _worker_records(self) -> dict[str, WorkerRecord]:
        return {k: WorkerRecord.from_dict(k, v) for k, v in self.state.workers.items()}

    def _put_worker(self, record: WorkerRecord) -> None:
        self.state.workers[record.story_key] = record.to_dict()

    def _coordinate(self) -> bool:
        """The parallel coordinator's loop; returns True when the sequential pick
        loop is to take over (`_settling`: the leftover units all landed), False
        when the run is over. It first answers a resume
        (`_resume_coordination`: a stale drain is cleared, each worker run
        re-adopted or re-dispatched). Then each tick, in order: honor a stop
        request (a graceful one with work pending becomes a ``stop`` drain); poll
        the running worker runs, adopting each BUILT or DEFERRED unit whose worker
        exited (a paused, dead or faulted one starts a drain); drain the
        integration lane in dispatch order (`_after_story` for each unit it
        retires, before the next head integrates; a pause it raises while
        workers run or a drain stands is recorded on the drain as its lane
        pause); then settle a standing drain or admit.

        Admission has two paths. With nothing pending (no worker running, the
        lane empty) it is the sequential pick, epic-boundary gate and run end
        included, and the picked ticket goes to a worker. With units pending
        and a slot free it admits the ready set
        (:meth:`TicketsWorkSource.ready`): no ticket behind a pending
        prerequisite and none of another epic, so epic boundaries, the run-end
        retrospective and a pick-time pause are all met at zero in flight.

        A drain (``state.draining``, :class:`~bmad_loop.coordinator.Drain`)
        admits nothing. Once no worker runs and the lane made no progress in a
        tick, a ``stop`` drain stops the run gracefully and any other pauses it
        once (:func:`~bmad_loop.coordinator.drain_pause`): at ``worker-drain``
        naming each worker run and its remedy, or with the lane's own pause
        re-raised (any blocking worker run still named in its reason). A
        config-digest drift is the ``policy-drift`` drain.

        While `_settling` (``max_parallel`` is 1 and the run resumed with
        parallel units not landed) nothing is admitted: running workers are
        polled and adopted and the lane lands their units in dispatch order;
        once nothing is pending, it returns True."""
        self._resume_coordination()
        while True:
            self._check_stop_while_coordinating()
            self._poll_workers()
            progressed = self._step_lane()
            records = self._worker_records()
            running = self.state.in_flight_keys()
            drain = self._drain()
            if drain is None and (
                self._policy_drifted or (self._admission_wanted(records) and self._config_drifted())
            ):
                self._start_policy_drift_drain()
                drain = self._drain()
            if drain is not None:
                self._note_hold(drain.trigger_unit, HOLD_DRAINING)
                if not running and not progressed:
                    self._settle_drain(drain)
            elif self.policy.scm.max_parallel <= 1:
                if not self._pending_work():
                    return True
            elif self._admit():
                return False
            self._coordinator_sleep(COORDINATOR_TICK_S)

    # -------------------------------------------------------- drain / resume

    def _start_policy_drift_drain(self) -> None:
        """Hold admission on a config-digest drift (`admission-held`,
        ``policy-drift``) and record the ``policy-drift`` drain."""
        self._note_hold("", HOLD_POLICY_DRIFT)
        self._start_drain(Drain("policy-drift", "", pause_reason=self._drift_reason))

    def _drain(self) -> Drain | None:
        raw = self.state.draining
        return Drain.from_dict(raw) if raw is not None else None

    def _start_drain(self, incoming: Drain) -> None:
        """Merge ``incoming`` into the standing drain (`merge_drain`), persisting
        it only when the stored drain changed: `drain-started` when its cause
        changed, `drain-lane-paused` when a lane pause was first recorded."""
        current = self._drain()
        merged = merge_drain(current, incoming)
        if merged == current:
            return
        self.state.draining = merged.to_dict()
        self._save()
        if current is None or (merged.reason, merged.trigger_unit) != (
            current.reason,
            current.trigger_unit,
        ):
            self.journal.append(
                "drain-started", reason=merged.reason, story_key=merged.trigger_unit or None
            )
        lane = merged.lane
        if lane is not None and (current is None or current.lane is None):
            self.journal.append(
                "drain-lane-paused", stage=lane.stage, story_key=lane.story_key or None
            )

    def _graceful_stop_pending(self) -> bool:
        """A graceful stop is also pending when the coordinator already consumed
        the request into a ``stop`` drain (`_check_stop_while_coordinating`): a
        unit the lane lands under it skips its done_checkpoint, as a sequential
        run's last story before a graceful stop does. A stored ``stop`` drain
        means no pause stands (`merge_drain` keeps a pause above a stop). Only
        a drain this process recorded counts: one an earlier process left is
        stale until `_resume_coordination` clears it, and a unit the resume's
        replay pass or `_finish_inflight` lands before that keeps its
        checkpoint.

        Under a standing drain of any other cause, no stop is pending, even with
        a request lodged since the tick-head check: `_check_stop_while_coordinating`
        only notes it (`drain-stop-noted`) and the run pauses as the drain
        settles, so the unit keeps its done_checkpoint."""
        drain = self._drain() if self._coordination_resumed else None
        if drain is not None:
            return drain.reason == "stop"
        return super()._graceful_stop_pending()

    def _pending_work(self) -> bool:
        return bool(self.state.in_flight_keys() or self.state.integration_queue)

    def _check_stop_while_coordinating(self) -> None:
        """`_check_stop_request`, with a graceful stop that finds work pending
        turned into a ``stop`` drain (running workers finish and integrate, then
        the run stops). Under a standing pause drain the stop is only journaled
        (`drain-stop-noted`) whether or not work is still pending: the run still
        pauses, as the drain settles. A hard stop propagates."""
        try:
            self._check_stop_request()
        except RunStopped as stop:
            if not stop.graceful:
                raise
            current = self._drain()
            if current is not None and current.reason != "stop":
                self.journal.append("drain-stop-noted", reason=current.reason)
                return
            if not self._pending_work():
                raise
            self._start_drain(Drain("stop", ""))

    def _step_lane(self) -> bool:
        """`_drain_lane`, unless a pause the lane raised already stands (the lane
        stays frozen until the resume, as a sequential run's would), whatever
        drain recorded it. A `RunPaused` out of the lane is recorded on the drain
        as its lane pause (:class:`~bmad_loop.coordinator.LanePause`, starting a
        ``pause`` drain when none stands), and the drain re-raises it once the
        workers settle; only with no drain standing and no worker running does
        it propagate at once, as a sequential run's would."""
        drain = self._drain()
        if drain is not None and drain.lane is not None:
            return False
        try:
            return self._drain_lane()
        except RunPaused as p:
            if self._drain() is None and not self.state.in_flight_keys():
                raise
            usage = p.usage_limit
            key = p.story_key or ""
            self._start_drain(
                Drain(
                    "pause",
                    key,
                    lane=LanePause(
                        p.stage,
                        p.reason,
                        key,
                        reset_at=usage.reset_at if usage is not None else None,
                        limit_class=usage.limit_class if usage is not None else None,
                    ),
                )
            )
            return False

    def _settle_drain(self, drain: Drain) -> NoReturn:
        """End a drain that has nothing left to wait for: a ``stop`` with no lane
        pause stops the run gracefully; anything else pauses once
        (`drain_pause`: a lane pause leads, any blocking worker run still named),
        carrying usage-limit facts only when that pause is itself a usage-limit
        one (`drain_usage_facts`)."""
        self._save()
        if drain.reason == "stop" and drain.lane is None:
            raise RunStopped(graceful=True)
        reason, stage, key = drain_pause(
            drain, self._worker_records(), parent_run_id=self.state.run_id
        )
        pause = RunPaused(reason, stage, key or None)
        facts = drain_usage_facts(drain)
        if facts is not None:
            pause.usage_limit = UsageLimitPause(*facts)
        raise pause

    def _resume_coordination(self) -> None:
        """Answer a resume before the first tick: a persisted drain is cleared
        (`drain-cleared`; the resume is the operator's answer to it), then every
        worker run not yet built, deferred or integrated is re-adopted in
        dispatch order (`_readopt_workers`)."""
        self._clear_stale_drain()
        self._coordination_resumed = True
        self._readopt_workers()

    def _readopt_workers(self) -> None:
        """Re-adopt each unfinished worker run of a resumed coordinator, in
        dispatch order, from its liveness, its run dir and its own state:

        * alive, or ``unknown`` (incl. a pid file not yet naming the recorded
          pid while that pid is alive, `_worker_liveness`) → ``running``
          (`worker-readopted`); never re-dispatched, so a worker is never driven
          twice. A record with no pid whose run is composed but read dead is
          re-read once the composer's publication under the worker's state lock
          is done (`composed_worker_engine`): a pid file then naming a process
          that is not dead readopts that process, its pid and identity recorded,
          never a ``resume`` that would only refuse and leave the record
          following its exit; a pid file that cannot be re-read is ``faulted``
          plus a pause drain;
        * dead with a BUILT/DEFERRED outcome → ``running``, so the first poll
          adopts it as for any exited worker;
        * dead with no outcome, or a stale one (not BUILT/DEFERRED: a pause the
          operator's ``bmad-loop resume <worker>`` answered), but a finished
          BUILT/DEFERRED run state (it died before publishing, or the write
          faulted) → its outcome republished from that state
          (`republish_worker_outcome`, ``worker-outcome-republished``), then
          ``running`` as above: a finished run refuses ``resume``. An
          unfinished run's outcome is never replaced, so an approval pause it
          still holds reads paused below;
        * dead and never composed as a run (no ``state.json``) → a fresh spawn
          under a new run id in the same slot, dispatch order and base
          (`worker-redispatched`, ``fresh``). A record with no pid (its launch
          interrupted before the pid was saved, so nothing proves that launch
          gone) first has its run id fenced (`_fence_unrecorded_launch`); a run
          dir that launch already claimed is unresolved → ``faulted`` plus a
          pause drain, never a second worker;
        * dead with an unreadable outcome or run state → ``faulted`` plus a
          pause drain (`_fault_worker`), and the next worker is still re-adopted;
          the next resume retries it;
        * dead with its story still escalated → ``paused`` plus a pause drain:
          only ``bmad-loop resolve <worker>`` re-arms it;
        * dead and paused at an approval stage (`APPROVAL_STAGES`: a plan
          checkpoint, an owed plan review, a spec approval) → ``paused`` plus a
          pause drain, never resumed here: resuming it is the approval, which
          only the operator's own ``bmad-loop resume <worker>`` gives — so a hard
          stop or crash that left the record unsettled never approves it
          silently. Once the operator resumed it, it reads alive or built above;
        * dead otherwise (paused short of an escalation or an approval, stopped,
          crashed) → ``bmad-loop resume <worker>`` (`worker-redispatched`,
          ``resume``).

        A ``faulted`` record (an earlier coordinator could not take its outcome)
        is retried the same way: a BUILT/DEFERRED outcome goes back to
        ``running`` and the first poll adopts it again."""
        for key in self._unsettled_worker_keys():
            record = WorkerRecord.from_dict(key, self.state.workers[key])
            run_dir = runs.run_dir_for(self.paths.project, record.run_id)
            liveness = self._worker_liveness(record, run_dir)
            if liveness == "dead" and not record.pid and runs.is_run(run_dir):
                try:
                    liveness, pid, identity = composed_worker_engine(run_dir)
                except RunStopped:
                    raise  # a hard stop landing mid-read is a stop, never this worker's fault
                except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                    self._fault_worker(
                        record, f"its run's engine pid cannot be re-read ({e}); inspect it"
                    )
                    continue
                if pid is not None and liveness != "dead":
                    record = replace(record, pid=pid, pid_identity=identity)
            if liveness != "dead":
                self._put_worker(replace(record, state="running"))
                self._save()
                self.journal.append(
                    "worker-readopted", story_key=key, run_id=record.run_id, liveness=liveness
                )
                continue
            if not runs.is_run(run_dir):
                if not record.pid and not self._fence_unrecorded_launch(record, run_dir):
                    continue
                self._redispatch_fresh(record)
                continue
            try:
                outcome = workerrun.read_worker_outcome(run_dir)
            except workerrun.WorkerOutcomeError as e:
                self._fault_worker(record, _unreadable_outcome_detail(e))
                continue
            phase = outcome.get("phase") if outcome is not None else None
            if phase in ("built", "deferred"):
                self._put_worker(replace(record, state="running"))
                self._save()
                continue
            try:
                worker_state = load_state(run_dir)
            except RunStopped:
                raise  # a hard stop landing mid-read is a stop, never this worker's fault
            except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                self._fault_worker(record, f"its run state cannot be read ({e}); inspect it")
                continue
            if worker_state.finished:
                try:
                    republished = republish_worker_outcome(
                        run_dir, parent_run_id=self.state.run_id, story_key=key
                    )
                except RunStopped:
                    raise  # a hard stop landing mid-republish is a stop, never this worker's fault
                except Exception as e:  # noqa: BLE001 — a fault this worker drains on, visibly
                    self._fault_worker(
                        record, f"its finished state's outcome cannot be republished ({e})"
                    )
                    continue
                if republished is not None:
                    self._put_worker(replace(record, state="running"))
                    self._save()
                    self.journal.append(
                        "worker-outcome-republished",
                        story_key=key,
                        run_id=record.run_id,
                        phase=republished,
                    )
                    continue
            if resume_skipped_escalation_keys(worker_state):
                reason = worker_state.paused_reason or "escalated"
                self._put_worker(
                    replace(record, state="paused", detail=reason, pause_stage=PAUSE_ESCALATION)
                )
                self._save()
                self._start_drain(
                    Drain(
                        "usage-limit" if reason.startswith(USAGE_LIMIT_REASON_PREFIX) else "pause",
                        key,
                        reset_at=worker_state.paused_reset_at,
                        limit_class=worker_state.paused_limit_class,
                    )
                )
                continue
            stage = worker_state.paused_stage or ""
            if stage in APPROVAL_STAGES:
                detail = (worker_state.paused_reason or stage) + _approval_spec_hint(
                    worker_state, key
                )
                self._put_worker(replace(record, state="paused", detail=detail, pause_stage=stage))
                self._save()
                self._start_drain(Drain("pause", key))
                continue
            handle = self._worker_spawner.resume(
                self.paths.project,
                record.run_id,
                worker_log_path(self.run_dir, key),
                slot=record.slot,
                slots=self._worker_slots(),
            )
            self._worker_handles[key] = handle
            self._put_worker(
                replace(
                    record,
                    state="running",
                    pid=handle.pid,
                    pid_identity=handle.identity,
                    detail="",
                    pause_stage="",
                )
            )
            self._save()
            self.journal.append(
                "worker-redispatched", story_key=key, run_id=record.run_id, mode="resume"
            )

    def _worker_liveness(self, record: WorkerRecord, run_dir: Path) -> str:
        """``record``'s liveness (`coordinator_io.worker_liveness`): the
        spawner's read, except that a worker this process holds no launch handle
        for reads ``unknown``, not ``dead``, while its run's pid file does not
        name its recorded pid and that pid still names the launched process —
        a re-adopted worker still composing, or relaunched over its previous
        engine's stale pid file. Shared by `_readopt_workers` and
        `_poll_workers`, so the first poll after a resume never reads dead what
        the re-adoption just read unknown."""
        handle = self._worker_handles.get(record.story_key)
        return worker_liveness(
            self._worker_spawner.liveness(run_dir, handle),
            run_dir,
            pid=record.pid,
            identity=record.pid_identity,
            handle=handle,
        )

    def _unsettled_worker_keys(self) -> list[str]:
        """Worker record keys not built, deferred or integrated, in dispatch order."""
        records = [
            r
            for r in self._worker_records().values()
            if r.state not in ("built", "deferred", "integrated")
        ]
        records.sort(key=lambda r: (r.dispatch_seq is None, r.dispatch_seq or 0, r.story_key))
        return [r.story_key for r in records]

    def _fence_unrecorded_launch(self, record: WorkerRecord, run_dir: Path) -> bool:
        """Whether ``record``'s launch, interrupted before its pid was saved, is
        ruled out: its run id is fenced (`fence_worker_launch`), so a launch still
        starting can never compose it. Otherwise that launch claimed the run dir
        and may still be composing it (or died mid-composition), or the fence
        cannot be written: the record is ``faulted`` with a pause drain
        (`_fault_worker`), and the next resume asks again."""
        try:
            if fence_worker_launch(run_dir):
                return True
            detail = (
                f"its launch was interrupted before its pid was recorded, and that launch "
                f"claimed worker run {record.run_id} without composing it, so it may still "
                f"be starting; resume again once it has composed, or remove {run_dir} if no "
                "worker process runs"
            )
        except OSError as e:
            detail = (
                f"its launch was interrupted before its pid was recorded, and worker run "
                f"{record.run_id} cannot be fenced against it ({e}); inspect it"
            )
        self._fault_worker(record, detail)
        return False

    def _redispatch_fresh(self, record: WorkerRecord) -> None:
        """Spawn a worker whose run was never composed again, under a new run id
        in the record's slot, dispatch order and base."""
        fresh = replace(
            record,
            run_id=self._new_worker_run_id(),
            pid=0,
            pid_identity=None,
            state="running",
            detail="",
            pause_stage="",
        )
        self._put_worker(fresh)
        self._save()
        self._spawn_worker(fresh)
        self.journal.append(
            "worker-redispatched", story_key=fresh.story_key, run_id=fresh.run_id, mode="fresh"
        )

    @staticmethod
    def _worker_spec_hint(run_dir: Path, key: str) -> str:
        """`_approval_spec_hint` from the worker run's own state; a state that
        cannot be read says so in the hint (it only names a path to review)."""
        try:
            return _approval_spec_hint(load_state(run_dir), key)
        except RunStopped:
            raise  # a hard stop landing mid-read is a stop, never an unreadable spec
        except Exception as e:  # noqa: BLE001 — named in the pause reason, visibly
            return f" (its spec path cannot be read: {e})"

    def _fault_worker(self, record: WorkerRecord, detail: str) -> None:
        """Record an exited worker run whose outcome the coordinator cannot take
        (an unreadable ``worker-outcome.json`` or run state, a refused adoption)
        as ``faulted`` with ``detail`` (`worker-faulted`), and start a pause
        drain: its siblings keep being polled and adopted, the drain settles
        into a ``worker-drain`` pause naming it (`drain_pause`), and the resume
        retries it (`_readopt_workers`)."""
        self._put_worker(replace(record, state="faulted", detail=detail, pause_stage=""))
        self._worker_handles.pop(record.story_key, None)
        self.journal.append(
            "worker-faulted", story_key=record.story_key, run_id=record.run_id, error=detail
        )
        self._save()
        self._start_drain(Drain("pause", record.story_key))

    def _fan_out_hard_stop(self) -> None:
        """Stop every running worker run (and any this process holds a handle
        for) through the spawner with its launch handle, recording each
        ``stopped`` (`worker-stop`). The records are saved before they are
        journaled, so a journal that cannot be written loses no ``stopped``
        record (`Engine._fan_out_hard_stop_guarded` reports that fault)."""
        if not self.state.workers:
            return
        keys = list(dict.fromkeys([*self.state.in_flight_keys(), *self._worker_handles]))
        results = stop_worker_runs(
            self.paths.project,
            self.state,
            spawner=self._worker_spawner,
            keys=keys,
            handles=self._worker_handles,
        )
        for key, *_ in results:
            self._worker_handles.pop(key, None)
        self._save()
        for key, run_id, outcome, error in results:
            self.journal.append("worker-stop", story_key=key, run_id=run_id, outcome=outcome)
            if error is not None:
                self.journal.append("worker-stop-error", story_key=key, error=error)

    def _replay_defers_to_lane(self, task: StoryTask, *, landing_recorded: bool) -> bool:
        """A coordinator's queued BUILT unit integrates through the lane, in
        dispatch order, never ahead of it in the resume's replay pass. The
        exception is the lane's head whose landing is recorded: an integration
        cut short between its merge (and its worktree's teardown) and the save
        of its landing phase. The replay pass validates that record against the
        target and finishes the carry and post-landing writes without reopening
        the removed worktree (or pauses when the target does not hold it), where
        the lane would reopen it and escalate. The lane then retires it and runs
        its `_after_story` (`_lane_runs_after_story`)."""
        queued = self._coordinating and task.story_key in self.state.integration_queue
        return queued and not (landing_recorded and self._lane_head() == task.story_key)

    def _lane_runs_after_story(self, task: StoryTask) -> bool:
        """A coordinator's queued unit meets `_after_story` when the lane retires
        it (`_drain_lane`), not in the resume's replay pass."""
        return self._coordinating and task.story_key in self.state.integration_queue

    def _lane_head(self) -> str | None:
        """The integration lane's effective head: the first queued unit the lane
        would not retire as it stands (a task that is not terminal)."""
        for key in self.state.integration_queue:
            task = self.state.tasks.get(key)
            if task is not None and not task.terminal:
                return key
        return None

    def _worker_slots(self) -> int:
        """The slot count a worker run is told (``BMAD_LOOP_SLOTS``):
        ``max_parallel``, or the highest slot a worker record still holds when
        that is higher (a run `_settling` under a lowered max_parallel), so a
        re-dispatched worker's slot never exceeds its slot count."""
        held = [r.slot for r in self._worker_records().values() if r.state != "integrated"]
        return max([self.policy.scm.max_parallel, *held])

    def _candidate_verify_env(self) -> dict[str, str]:
        """A coordinating run's candidate ``[verify]`` pass gets a slot of its
        own, one past every worker's (`_worker_slots` + 1, as both
        ``BMAD_LOOP_SLOT`` and ``BMAD_LOOP_SLOTS``, so the pair stays 1-based and
        in range), so a suite that partitions ports or databases by slot never
        lands on a worker still verifying. A serial run's pass gets none."""
        if not self._coordinating:
            return {}
        reserved = self._worker_slots() + 1
        return envvars.slot_env(reserved, reserved)

    def _admission_wanted(self, records: Mapping[str, WorkerRecord]) -> bool:
        """Whether this tick would try to admit: nothing pending, or a slot free."""
        if not self.state.in_flight_keys() and not self.state.integration_queue:
            return True
        return free_slot(records, self.policy.scm.max_parallel) is not None

    def _config_drifted(self) -> bool:
        """Probe the on-disk config digest against the run's trusted one (the
        out-of-tree pin, else state's), then the plugin grant store against the
        grant set this run stamped, latching the first mismatch and its reason. A
        probe that raises counts as drift, and so does a grant stamp that cannot be
        read: a worker launched now would refuse the same way. A `RunStopped` (a
        stop signal landing mid-probe) is a stop, never drift."""
        if self._policy_drifted:
            return True
        pinned, _fault = runs.read_trusted_config_digest(self.paths.project, self.state.run_id)
        trusted = self.state.trusted_config_digest if pinned is None else pinned
        if self._probe(self._digest_probe) != trusted:
            self._latch_drift(_POLICY_DRIFT_REASON)
        else:
            stamp, _fault = runs.read_trusted_grants_digest(self.paths.project, self.state.run_id)
            if stamp is None or self._probe(self._grants_probe) != stamp:
                self._latch_drift(_GRANTS_DRIFT_REASON)
        return self._policy_drifted

    @staticmethod
    def _probe(probe: Callable[[], str]) -> str | None:
        """``probe()``, or None when it raises (drift, fail closed)."""
        try:
            return probe()
        except RunStopped:
            raise  # a hard stop landing mid-probe is a stop, never drift
        except Exception:  # noqa: BLE001 — an unreadable config is drift, fail closed
            return None

    def _latch_drift(self, reason: str) -> None:
        self._policy_drifted = True
        self._drift_reason = reason

    def _note_hold(
        self,
        key: str,
        reason: str,
        *,
        cause: str | None = None,
        stage: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Journal `admission-held` once per (ticket, reason) per process: ``cause``
        (a pick halt's), ``stage`` and ``detail`` (a pick-time pause's stage and
        reason) only when given. Each optional field is a literal key of ``extra``
        so the journal guard reads it."""
        if (key, reason) in self._admission_noted:
            return
        self._admission_noted.add((key, reason))
        extra: dict[str, str] = {}
        if cause is not None:
            extra["cause"] = cause
        if stage is not None:
            extra["stage"] = stage
        if detail is not None:
            extra["detail"] = detail
        self.journal.append("admission-held", story_key=key or None, reason=reason, **extra)

    @contextlib.contextmanager
    def _quiet_pause_probe(self) -> Iterator[None]:
        """Run the coordinator's admission gates with ``_quiet_pauses`` on: a
        pick-time gate still raises its `RunPaused`, but journals no pause row and
        sends no notice, since admission holds the ticket rather than pausing the
        run. Restored in ``finally``, so any exception leaves the flag off."""
        self._quiet_pauses = True
        try:
            yield
        finally:
            self._quiet_pauses = False

    def _poll_workers(self) -> None:
        """Observe every running worker run once. An exited worker is classified
        from its ``worker-outcome.json`` (never its exit code): a BUILT or
        DEFERRED unit is adopted (`adopt_worker_unit`) into ``state.tasks``; a
        paused or outcome-less one keeps its reason in the record's ``detail``
        (a paused one its pause stage in ``pause_stage``, and at an approval
        stage the spec to review) and starts a drain (``usage-limit`` when the
        worker paused on a usage limit, carrying its reset facts; else
        ``pause``). An unreadable outcome or a refused adoption marks the record
        ``faulted`` and starts a pause drain (`_fault_worker`); the rest are
        still polled. The poll reads the outcome alone: a worker that finished
        without publishing (no outcome, or a stale pause an operator's resume
        answered) drains here, and the parent's resume republishes it from the
        worker's finished state (`_readopt_workers`)."""
        for key in self.state.in_flight_keys():
            record = WorkerRecord.from_dict(key, self.state.workers[key])
            run_dir = runs.run_dir_for(self.paths.project, record.run_id)
            liveness = self._worker_liveness(record, run_dir)
            outcome: dict[str, Any] | None = None
            if liveness == "dead":
                try:
                    outcome = workerrun.read_worker_outcome(run_dir)
                except workerrun.WorkerOutcomeError as e:
                    self._fault_worker(record, _unreadable_outcome_detail(e))
                    continue
            phase = outcome.get("phase") if outcome is not None else None
            pause = outcome.get("pause") if outcome is not None else None
            state = worker_state_from_observation(
                outcome_phase=phase if isinstance(phase, str) else None,
                paused=isinstance(pause, dict),
                liveness=liveness,
            )
            if state == "running":
                continue
            detail = ""
            pause_stage = ""
            if state in ("built", "deferred"):
                try:
                    task = adopt_worker_unit(
                        project=self.paths.project,
                        parent_run_dir=self.run_dir,
                        parent_run_id=self.state.run_id,
                        worker_run_dir=run_dir,
                        story_key=key,
                        dispatch_seq=record.dispatch_seq,
                        dispatch_base=record.dispatch_base,
                        on_degrade=lambda reason, key=key, run_id=record.run_id: (
                            self.journal.append(
                                "worker-handoff-dedupe-unread",
                                story_key=key,
                                run_id=run_id,
                                reason=reason,
                            )
                        ),
                    )
                except WorkerAdoptionError as e:
                    self._fault_worker(record, f"its unit cannot be adopted ({e})")
                    continue
                self.state.tasks[key] = task
            elif state == "paused":
                assert isinstance(pause, dict)
                detail = str(pause.get("reason") or "paused")
                pause_stage = str(pause.get("stage") or "")
                if pause_stage in APPROVAL_STAGES:
                    detail += self._worker_spec_hint(run_dir, key)
            elif outcome is None:
                detail = f"worker run {record.run_id} exited without an outcome"
                if self._config_drifted():
                    detail += f" ({self._drift_reason})"
            else:
                detail = f"worker run {record.run_id} ended in phase {phase or 'none'}"
            self._put_worker(replace(record, state=state, detail=detail, pause_stage=pause_stage))
            self._worker_handles.pop(key, None)
            self.journal.append(
                "worker-finished",
                story_key=key,
                run_id=record.run_id,
                outcome=state,
                phase=phase if isinstance(phase, str) else None,
                commit_sha=(outcome or {}).get("commit_sha"),
            )
            self._save()
            if state == "paused":
                assert isinstance(pause, dict)
                usage = detail.startswith(USAGE_LIMIT_REASON_PREFIX)
                self._start_drain(
                    Drain(
                        "usage-limit" if usage else "pause",
                        key,
                        reset_at=_str_or_none(pause.get("reset_at")),
                        limit_class=_str_or_none(pause.get("limit_class")),
                    )
                )
            elif state == "dead":
                self._start_drain(Drain("pause", key))

    def _drain_lane(self) -> bool:
        """Step the integration lane one retired head at a time until it makes no
        progress, running `_after_story` for each unit it retires (except an
        escalated one) before the next head integrates, as `Engine._loop` does
        after each story — so a done_checkpoint pause lands before anything
        behind it is merged, and is never lost to a later head's pause. Then
        settle the worker records. Returns whether anything was retired."""
        progressed = False
        try:
            while True:
                retired = self._integration_lane_step(limit=1)
                if not retired:
                    break
                progressed = True
                for key in retired:
                    task = self.state.tasks.get(key)
                    if task is not None and task.phase is not Phase.ESCALATED:
                        self._after_story(task)
        finally:
            self._settle_worker_records()
        return progressed

    def _settle_worker_records(self) -> None:
        """Mark every worker record the lane has retired ``integrated``."""
        settled = {
            k: r.to_dict()
            for k, r in settle_after_lane(
                self._worker_records(),
                self.state.integration_queue,
                self.state.integration_cursor,
            ).items()
        }
        if settled != self.state.workers:
            self.state.workers = settled
            self._save()

    def _admit(self) -> bool:
        """One admission round; True when the run has nothing left to do (the
        sequential path's max-stories stop or run end)."""
        records = self._worker_records()
        max_parallel = self.policy.scm.max_parallel
        if not self.state.in_flight_keys() and not self.state.integration_queue:
            if self.max_stories is not None and self._dispatched_count() >= self.max_stories:
                self.journal.append("max-stories-reached", count=self._dispatched_count())
                self._run_end_retrospective()
                return True
            self._emit("pre_pick_next")
            story = self._pick_next()
            self._emit("post_pick_next", story_key=(story.key if story is not None else None))
            if story is None:
                self._run_end_retrospective()
                self._maybe_auto_sweep("run-end", "run-end")
                return True
            self._refuse_gated_story(story.key)
            if self.state.current_epic is not None and story.epic != self.state.current_epic:
                self._epic_boundary(self.state.current_epic, story.epic)
            self.state.current_epic = story.epic
            self._dispatch_worker(story.key)
            return False
        free = max_parallel - len(self.state.in_flight_keys())
        if free <= 0 or free_slot(records, max_parallel) is None:
            return False
        limit = free
        if self.max_stories is not None:
            limit = min(limit, self.max_stories - self._dispatched_count())
            if limit <= 0:
                self._note_hold("", HOLD_MAX_STORIES)
                return False
        pending = pending_integration_keys(
            self.state.integration_queue, self.state.integration_cursor
        )
        barrier = frozenset(
            task.ticket.epic_slug
            for key in pending
            if (task := self.state.tasks.get(key)) is not None and task.ticket is not None
        )
        ready = self._tickets_source.ready(
            self._phases(), pending=pending, barrier_epics=barrier, limit=limit
        )
        self._journal_pick_notes(ready.notes)
        for label, reason in ready.held:
            self._note_hold(label, reason)
        stop = ready.stop
        if isinstance(stop, Halt):
            self._note_hold(stop.key, HOLD_PICK_HALT, cause=stop.cause)
        elif isinstance(stop, Skip) and stop.reason != SKIP_EMPTY:
            self._note_hold("", HOLD_PICK_HALT, cause=stop.reason)
        for n, decision in enumerate(ready.dispatches):
            # The run loop probed the digest before this round; a spawn in it
            # can drift the config, so every later dispatch probes again. A
            # drift records its `policy-drift` drain here, not at the next tick:
            # a graceful stop lodged in between would otherwise become a `stop`
            # drain first, and the run would stop (its landed units skipping
            # their done_checkpoint) instead of pausing on the drift. Recorded
            # first, the drift outranks that stop (`merge_drain`), which is only
            # noted (`drain-stop-noted`).
            if n and self._config_drifted():
                self._start_policy_drift_drain()
                break
            try:
                with self._quiet_pause_probe():
                    self._dispatch_ref(decision)
                    self._refuse_gated_story(decision.ref)
            except RunPaused as p:
                # Not a pause while units are pending: the ticket waits, and the
                # sequential pick at zero pending meets the same gate for real.
                # The probe kept the gate's pause row and notice unwritten (they
                # would repeat every round), so the hold carries the reason.
                self._picked.pop(decision.ref, None)
                self._note_hold(decision.ref, HOLD_PICK_PAUSE, stage=p.stage, detail=p.reason)
                break
            self._dispatch_worker(decision.ref)
        return False

    def _dispatch_worker(self, key: str) -> None:
        """Register ``key``'s placeholder task (PENDING, its binding and the
        target tip as its dispatch base), stamp its dispatch order and enqueue it
        (`_record_dispatch`), record a running worker in a free slot, save, then
        start the worker run and record its pid. No work clock opens here: the
        worker run owns the unit's."""
        max_parallel = self.policy.scm.max_parallel
        slot = free_slot(self._worker_records(), max_parallel)
        if slot is None:
            raise RuntimeError(f"no free worker slot for {key} (max_parallel {max_parallel})")
        base = verify.rev_parse_revision(self.paths.repo_root, self.state.target_branch or "HEAD")
        task = StoryTask(story_key=key, epic=0)
        task.ticket = self._picked.pop(key, None)
        task.dispatch_base = base
        self.state.tasks[key] = task
        self._record_dispatch(task)
        record = WorkerRecord(
            story_key=key,
            run_id=self._new_worker_run_id(),
            slot=slot,
            pid=0,
            dispatch_seq=task.dispatch_seq,
            dispatch_base=base,
            state="running",
        )
        self._put_worker(record)
        self._save()
        self._spawn_worker(record)
        self.journal.append(
            "worker-dispatched",
            story_key=key,
            run_id=record.run_id,
            slot=slot,
            dispatch_seq=task.dispatch_seq,
            dispatch_base=base,
        )

    def _spawn_worker(self, record: WorkerRecord) -> None:
        """Start ``record``'s worker run (already saved ``running``) and record its pid."""
        key = record.story_key
        handle = self._worker_spawner.spawn(
            WorkerSpawnRequest(
                project=self.paths.project,
                parent_run_id=self.state.run_id,
                unit=key,
                base=record.dispatch_base,
                run_id=record.run_id,
                slot=record.slot,
                slots=self._worker_slots(),
                log_path=worker_log_path(self.run_dir, key),
            )
        )
        self._worker_handles[key] = handle
        self._put_worker(replace(record, pid=handle.pid, pid_identity=handle.identity))
        self._save()

    def _new_worker_run_id(self) -> str:
        """A fresh run id no run dir and no recorded worker already uses."""
        taken = {str(r.get("run_id", "")) for r in self.state.workers.values()}
        while True:
            run_id = runs.new_run_id()
            if run_id not in taken and not runs.run_dir_for(self.paths.project, run_id).exists():
                return run_id

    # --------------------------------------------------------------- picking

    def _pick_next(self) -> WorkRef | None:
        self._repause_inrun_escalation()  # raises when one is live
        decision = self._tickets_source.decide(
            self._phases(), gate=self._ticket_epic_boundary_check
        )
        self._journal_pick_notes(decision.notes)
        if isinstance(decision, Halt):
            self._halt_pick(WorkHalt(key=decision.key, cause=decision.cause, payload=decision))
        if isinstance(decision, Skip):
            if decision.reason == SKIP_PARKED:
                self._finish_parked(decision)
            return None
        return self._dispatch_ref(decision)

    def _dispatch_ref(self, decision: Dispatch) -> WorkRef:
        """Resolve the picked ticket's binding before anything registers it, so a
        ``find`` fault pauses with no task recorded and a resume re-picks. The
        dirty-initiative gate runs first, for the same reason."""
        self._gate_dirty_initiative(decision.ref, decision.row)
        try:
            found = self.ticket_tree.find(decision.ref)
        except TicketsError as e:
            self._pause_ticket_pick(
                Halt("tree-fault", decision.ref, decision.row, f"tickets.py {e.kind}: {e}")
            )
        self._gate_ignored_plan(decision.ref, decision.row, Path(found.plan))
        self._picked[decision.ref] = ticket_binding(found)
        return TicketRef(key=decision.ref, row=decision.row)

    def _bind_worker_unit(self, key: str) -> None:
        """A worker run's (`workerrun`) bind of its seeded ticket: `_dispatch_ref`
        without the dirty-initiative gate. Pick-time admission (hitl, refine, plan
        checkpoint, dependencies, a dirty initiative) is the coordinator's, and the
        main checkout may be mid-integration under its lane, so the worker asks only
        what it alone can: the tree lookup (a fault pauses with no task recorded)
        and the ignored-plan gate. `_run_story` then attaches the binding."""
        try:
            found = self.ticket_tree.find(key)
        except TicketsError as e:
            self._pause_ticket_pick(Halt("tree-fault", key, None, f"tickets.py {e.kind}: {e}"))
        self._gate_ignored_plan(key, None, Path(found.plan))
        self._picked[key] = ticket_binding(found)

    def _gate_ignored_plan(self, ref: str, row: TicketRow | None, plan: Path) -> None:
        """Pause at ``ticket-tree``, before the picked ticket is opened, when a
        worktree unit's mark could not ride its commit: the store is tracked in
        the code checkout (T1, so the plan is marked in the mount inside the
        commit window) but the code repo ignores the plan ``find`` named.
        ``finalize_commit``'s ``add -A`` would leave the marked plan behind, the
        teardown would delete it with the mount, and the main checkout's ticket
        would stay unmarked — dispatched again, its dependents still blocked.

        Asked of the path ``find`` names, which a build may not have written yet:
        ``check-ignore`` answers for a path that does not exist. Not asked in
        place (the mark lands on the plan ``tickets.py`` reads) nor for a shared
        store (marked after the code lands, in the store). A probe fault pauses
        the same way: the gate fails closed."""
        if not self._isolated or self.paths.shared_store is not None:
            return
        try:
            ignored = verify.path_ignored(self.paths.repo_root, plan)
        except verify.GitError as e:
            detail = f"cannot read whether the code repository ignores {plan}: {e}"
        else:
            if not ignored:
                return
            detail = (
                f"the plan {plan} of {ref} is gitignored by the code repository, "
                "so under worktree isolation its mark could not ride the unit's commit "
                "and the ticket would stay unmarked; commit the plans with the "
                "initiative folder, or gitignore the whole store"
            )
        self._pause_ticket_pick(Halt(HALT_IGNORED_PLAN, ref, row, detail))

    def _gate_dirty_initiative(self, ref: str, row: TicketRow | None) -> None:
        """Pause at ``ticket-tree``, before the picked ticket is opened, when the
        checkout holds uncommitted edits under the initiative folder that this
        run does not own. The unit's commit stages the whole tree
        (``finalize_commit``'s ``add -A``), so a person's in-flight edit to a plan
        or ``tickets.toml`` would ride the unit's commit, and build-auto's own
        commit step refuses a dirty tree. The run's own writes there
        (:meth:`_run_owned_paths`) never trip it.

        Applies only to a store placed in the code checkout (the initiative
        folder under ``repo_root``); a store elsewhere is not staged by the
        unit's commit. A checkout whose status cannot be read pauses the same
        way: the gate fails closed."""
        folder = self.paths.initiative_folder
        repo = self.paths.repo_root
        if folder is None:
            return
        try:
            prefix = folder.resolve().relative_to(repo.resolve()).as_posix()
        except (OSError, RuntimeError, ValueError):
            return
        try:
            dirty = verify.dirty_paths(repo)
        except verify.GitError as e:
            self._pause_ticket_pick(
                Halt(
                    HALT_DIRTY_INITIATIVE,
                    ref,
                    row,
                    f"cannot read the checkout's status before opening {ref}: {e}",
                )
            )
        owned = self._run_owned_paths()
        touched = sorted(
            path
            for path in dirty
            if path_overlaps(path.rstrip("/"), prefix) and path.rstrip("/") not in owned
        )
        if not touched:
            return
        shown = ", ".join(touched[:5]) + (
            f" and {len(touched) - 5} more" if len(touched) > 5 else ""
        )
        self._pause_ticket_pick(
            Halt(
                HALT_DIRTY_INITIATIVE,
                ref,
                row,
                f"the initiative folder {prefix} has uncommitted changes this run does not "
                f"own ({shown}); commit or stash them before {ref} is built, "
                f"because the ticket's commit stages the whole tree",
            )
        )

    def _run_owned_paths(self) -> frozenset[str]:
        """Repo-relative paths under the initiative folder the run itself writes
        outside a unit's commit, which the dirty-initiative gate ignores: the
        deferred-work ledger, whose carry and defer paths can leave a tracked
        ledger's edits uncommitted (it lives in the initiative folder on v7)."""
        repo = self.paths.repo_root
        try:
            ledger = self.paths.deferred_work.resolve().relative_to(repo.resolve())
        except (OSError, RuntimeError, ValueError):
            return frozenset()
        return frozenset({ledger.as_posix()})

    def _run_story(self, task: StoryTask) -> None:
        # Attach the binding resolved at pick time the moment `_loop` registers
        # the task; a resumed task already carries its own.
        if task.ticket is None:
            task.ticket = self._picked.pop(task.story_key, None) or self._rebind(task)
            self._save()
        super()._run_story(task)

    def _rebind(self, task: StoryTask) -> TicketBinding:
        """Re-resolve an unbound task's binding from the tree. A host that died
        between `_loop` saving the new task and the attach above leaves it
        registered with no binding and no session; this re-reads what a fresh pick
        would, through the same gates as :meth:`_dispatch_ref`, so a unit the pick
        would have refused is not opened on the resume. A ``find`` fault or a
        gate pauses at ``ticket-tree``, and the resume retries."""
        self._gate_dirty_initiative(task.story_key, None)
        try:
            found = self.ticket_tree.find(task.story_key)
        except TicketsError as e:
            self._pause_ticket_pick(
                Halt("tree-fault", task.story_key, None, f"tickets.py {e.kind}: {e}")
            )
        self._gate_ignored_plan(task.story_key, None, Path(found.plan))
        self.journal.append("ticket-rebound", story_key=task.story_key)
        return ticket_binding(found)

    def _journal_pick_notes(self, notes: Iterable[PickNote]) -> None:
        for note in notes:
            seen = (note.kind, note.ref, f"{note.why}:{note.phase}")
            if seen in self._noted:
                continue
            self._noted.add(seen)
            if note.kind == NOTE_FOREIGN_ACTIVE:
                self.journal.append("ticket-foreign-active", ref=note.ref, status=note.why)
            else:
                self.journal.append("ticket-skipped", ref=note.ref, skip=note.why, phase=note.phase)

    def _finish_parked(self, decision: Skip) -> None:
        """Open tickets wait only behind tickets this run retired without
        finishing: the run ends, saying which, instead of finishing silently."""
        for ref in decision.waiting:
            seen = ("behind-parked", ref, "")
            if seen not in self._noted:
                self._noted.add(seen)
                self.journal.append("ticket-skipped", ref=ref, skip="behind-parked", phase="")
        gates.notify(
            self.policy,
            self.run_dir,
            "tickets run ended behind parked tickets",
            f"{', '.join(decision.waiting)} wait behind {', '.join(decision.held)}, which "
            f"this run did not finish — resolve those, then start a new run",
        )

    # ---------------------------------------------------------- epic boundary

    def _committed_epics(self) -> frozenset[str]:
        """Epic slugs this run committed at least one ticket of."""
        return committed_epics(self.state)

    def _ticket_epic_boundary_check(self, status_view: StatusView) -> None:
        """The epic boundary, run before every pick (on the pick's own ``status``
        view) and at run end, so it survives a pause and a resume
        (:func:`~bmad_loop.tickets_source.epic_boundary` decides, in build order):

        * a finished epic this run committed a ticket of, with no closure
          recorded: run the retrospective gate (:meth:`_ticket_epic_retro`),
          record its verdict in ``state.ticket_epic_closures``, journal
          ``ticket-epic-closure`` and pause at ``epic-boundary`` for a person to
          close the epic with bmad-agent-po;
        * a recorded ``rejected`` verdict on an epic still open and finished:
          pause again — closing the epic is the human override;
        * any other recorded verdict the operator resumed past: acknowledge it
          (``ticket_epic_closure_acked``), journal ``epic-closure-not-recorded``
          (the epic is still open) and go on; the pick's end-of-tree
          ``awaiting-closure`` halt skips an acknowledged epic too;
        * a recorded verdict no resume answered (``ticket_epic_closure_resumed``,
          set by the resume prologue): the run stopped between recording the
          closure and pausing for it, so pause for it now.

        Only the epics the run's selector admits (:meth:`PickScope.admits_epic`)
        are checked: a ``--story`` run admits none, so the epic its ticket
        finished is left to a later run (:meth:`_run_end_retrospective` journals
        it). bmad-loop never writes the epic's file: its status is read, never
        set."""
        scope = _pick_scope(self.state)
        for step in self._epic_boundary_steps(status_view):
            if not scope.admits_epic(step.slug):
                continue
            if step.action == BOUNDARY_ACK:
                self._ack_epic_closure(step)
                continue
            if step.action == BOUNDARY_RETRO:
                verdict = self._ticket_epic_retro(step.slug)
                self.state.ticket_epic_closures[step.slug] = verdict
                self._save()
                self.journal.append("ticket-epic-closure", epic_ref=step.slug, verdict=verdict)
                self._pause_epic_closure(step.slug, verdict)
            if step.action == BOUNDARY_PAUSE:
                self._pause_epic_closure(step.slug, step.verdict)
            if step.action == BOUNDARY_REJECTED:
                self._pause_ticket_pick(
                    Halt(
                        HALT_EPIC_REJECTED,
                        step.slug,
                        None,
                        f"{step.slug}'s retrospective verdict is rejected; close {step.slug} "
                        f"with bmad-agent-po before the run goes on",
                    )
                )

    def _epic_boundary_steps(self, status_view: StatusView) -> list[EpicBoundary]:
        return epic_boundary(
            status_view,
            self.state.ticket_epic_closures,
            frozenset(self.state.ticket_epic_closure_acked),
            self._committed_epics(),
            resumed=frozenset(self.state.ticket_epic_closure_resumed),
        )

    def _ack_epic_closure(self, step: EpicBoundary) -> None:
        """The operator resumed past an epic's one closure pause without closing
        it: acknowledge it so it never pauses again, and say so once."""
        self.state.ticket_epic_closure_acked.append(step.slug)
        self._save()
        self.journal.append("epic-closure-not-recorded", epic_ref=step.slug, verdict=step.verdict)

    def _pause_epic_closure(self, slug: str, verdict: str) -> NoReturn:
        detail = (
            f"close {slug} with bmad-agent-po (closure check; retrospective verdict: {verdict})"
        )
        if verdict == CLOSURE_REJECTED:
            detail += f"; the rejected verdict holds the run until {slug} is closed"
        self._pause_ticket_pick(Halt(HALT_EPIC_CLOSURE, slug, None, detail))

    def _run_end_retrospective(self) -> None:
        """The epic boundary at run end (an exhausted tree or ``--max-stories``):
        the same check as the pick's, on a fresh ``status`` read, so the run's
        last finished epic gets its retrospective and closure pause too. A tree
        that cannot be read journals ``retro-run-end-skipped``
        (``board-unreadable``) and pauses at ``ticket-tree``, as the pick's own
        read fault does: the epics this run committed are known to this run only,
        so finishing would lose the boundary for good. An epic this run finished
        outside its selector (a ``--story`` run's) journals
        ``retro-run-end-skipped`` (``out-of-scope``) instead. Store commits a
        landed mark still owes are settled first
        (:meth:`_settle_owed_store_commits`)."""
        self._settle_owed_store_commits()
        try:
            status_view = self.ticket_tree.status()
        except TicketsError as e:
            self.journal.append(
                "retro-run-end-skipped", epic=0, reason="board-unreadable", error=str(e)
            )
            self._pause_ticket_pick(Halt("tree-fault", "", None, f"tickets.py {e.kind}: {e}"))
        scope = _pick_scope(self.state)
        for step in self._epic_boundary_steps(status_view):
            if step.action == BOUNDARY_RETRO and not scope.admits_epic(step.slug):
                self.journal.append(
                    "retro-run-end-skipped", epic=0, epic_ref=step.slug, reason="out-of-scope"
                )
        self._ticket_epic_boundary_check(status_view)

    def _retro_doc(self, slug: str) -> Path:
        """Where the retrospective skill writes epic ``slug``'s document:
        ``<epic folder>/<slug>-retrospective.md``, beside the epic file, the epic
        folder named by its slug inside the initiative's breakdown folder — its
        ``tickets/`` folder, or the initiative folder in the flat layout
        (:func:`ticketlayout.retrospective_doc`). Raises ``OSError`` when the
        layout probe cannot stat."""
        folder = self.paths.initiative_folder or self.paths.output_folder
        return ticketlayout.retrospective_doc(folder, slug)

    def _read_retro_doc(self, slug: str) -> tuple[list[str], str, int]:
        """Read epic ``slug``'s retrospective document as ``(errors, verdict,
        mtime_ns)``: it must be a regular file (``lstat``, never followed) whose
        frontmatter names ``epic: <slug>`` and a ``verdict`` in
        :data:`~bmad_loop.engine.RETRO_VERDICTS`. ``verdict`` is "" unless every
        check passed; ``mtime_ns`` is -1 when the file cannot be stat'd, or its
        path cannot be resolved because the tree layout probe faulted."""
        try:
            doc = self._retro_doc(slug)
        except OSError as e:
            return [f"cannot find {slug}'s retrospective document: {e}"], "", -1
        name = doc.name
        try:
            st = doc.lstat()
        except FileNotFoundError:
            return [f"no retrospective document {name}"], "", -1
        except OSError as e:
            return [f"cannot stat {name}: {e}"], "", -1
        if not stat.S_ISREG(st.st_mode):
            return [f"{name} is not a regular file"], "", st.st_mtime_ns
        try:
            fm = verify.read_frontmatter(doc)
        except OSError as e:
            return [f"cannot read {name}: {e}"], "", st.st_mtime_ns
        errors: list[str] = []
        epic = fm.get("epic")
        if not isinstance(epic, str) or epic.strip() != slug:
            errors.append(f"{name} frontmatter epic is not {slug}")
        raw = fm.get("verdict")
        verdict = raw.strip().lower() if isinstance(raw, str) else ""
        if verdict not in RETRO_VERDICTS:
            errors.append(f"{name} frontmatter verdict is not one of {sorted(RETRO_VERDICTS)}")
        return errors, ("" if errors else verdict), st.st_mtime_ns

    def _verify_retro_ticket(
        self, slug: str, result: SessionResult | None, launched_ns: int
    ) -> tuple[list[str], str]:
        """Deterministic success checks for epic ``slug``'s auto-retro session,
        as ``(errors, verdict)``: a completed session whose ``result.json`` says
        ``done``, and a retrospective document (:meth:`_read_retro_doc`) written
        at or after the launch. Nothing the session said is taken on trust.
        ``result`` is None when the session raised."""
        errors: list[str] = []
        if result is not None:
            if result.status != "completed":
                errors.append(f"session status {result.status}, not completed")
            elif result_mapping(result.result_json).get("status") != "done":
                errors.append("result.json status is not done")
        doc_errors, verdict, mtime_ns = self._read_retro_doc(slug)
        errors.extend(doc_errors)
        if 0 <= mtime_ns < launched_ns:
            errors.append(f"{self._retro_doc(slug).name} predates the session")
        return errors, ("" if errors else verdict)

    def _retro_doc_uncommitted(self, slug: str) -> bool:
        """Whether epic ``slug``'s retrospective document is dirty in the code repo,
        or in a store with its own repository (T3/T4). A git fault, or a path that
        does not resolve (the layout probe included), reads as dirty:
        :meth:`_settle_retro_tree` re-reads the tree and pauses on it. Only a
        document outside a repository skips it."""
        try:
            doc = self._retro_doc(slug)
        except OSError:
            return True
        roots = [self.paths.repo_root]
        topology = self.store_topology
        if topology is not None and topology.store_repo is not None:
            roots.append(topology.store_repo)
        for root in roots:
            try:
                resolved, top = doc.resolve(), root.resolve()
            except (OSError, RuntimeError):
                return True
            try:
                rel = resolved.relative_to(top).as_posix()
            except ValueError:
                continue  # outside this repository
            try:
                if rel in verify.dirty_paths(root):
                    return True
            except verify.GitError:
                return True
        return False

    def _pause_retro_refused(self, slug: str, why: str) -> NoReturn:
        """Pause at ``epic-boundary`` before ``slug``'s auto retrospective, with no
        closure recorded, so the resume runs it."""
        raise RunPaused(
            f"{slug} boundary — its auto retrospective did not run: {why}; fix that, "
            f"then {self._resume_hint()}",
            PAUSE_EPIC_BOUNDARY,
            slug,
        )

    def _ticket_epic_retro(self, slug: str) -> str:
        """The retrospective gate for finished epic ``slug``; returns the closure
        to record: the document's verdict, or ``unknown`` when none was read.

        A valid document already on disk is the retro already done (journaled
        ``retro-auto-skipped`` ``already-done`` under ``auto``), whatever the mode.
        Under ``auto`` a valid document left uncommitted (an earlier leg that
        failed verification) is committed alone first, as a success would be.
        ``notify`` sends the nudge and ``never`` does nothing; both still pause
        for closure. ``auto`` runs ``/bmad-retrospective -H <slug>`` on the retro
        adapter, after the base pre-dispatch refusals. The passing ones record no
        closure, so the next pass re-enters here: ``stop-requested`` honors the
        stop, and ``dirty``/``git-error`` pause at ``epic-boundary``. Only
        ``skill-missing`` lasts and records ``unknown``. The session is verified
        (:meth:`_verify_retro_ticket`), and settles the tree: the document alone
        (``TicketsWorkSource.retro_commit_paths``) is committed, and anything else
        left dirty pauses before a closure is recorded, so a resume re-enters
        here. The ``retro-auto-*`` rows keep ``epic`` 0 and name the slug in
        ``epic_ref``."""
        mode = self.policy.gates.retrospective
        doc_errors, existing, _ = self._read_retro_doc(slug)
        if not doc_errors:
            if mode == "auto":
                self._skip_auto_retro(0, "already-done", epic_ref=slug)
                if self._retro_doc_uncommitted(slug):
                    self._settle_retro_tree(0, True, [self._retro_doc(slug)], epic_ref=slug)
            return existing
        if mode == "notify":
            gates.notify(
                self.policy,
                self.run_dir,
                f"{slug} tickets complete",
                f"retrospective suggested: run /bmad-retrospective -H {slug} before closing it",
            )
        if mode != "auto":
            return RETRO_VERDICT_UNKNOWN
        if graceful_stop_requested(self.run_dir):
            self._skip_auto_retro(0, "stop-requested", epic_ref=slug)
            self._check_stop_request()
            self._pause_retro_refused(slug, "a stop was requested")  # a racing take
        try:
            clean = verify.worktree_clean(self.workspace.root, project=self.workspace.paths.project)
        except verify.GitError as e:
            self._skip_auto_retro(0, "git-error", str(e), epic_ref=slug)
            self._pause_retro_refused(slug, f"git could not read the worktree ({e})")
        if not clean:
            self._skip_auto_retro(0, "dirty", epic_ref=slug)
            self._pause_retro_refused(slug, "the tree has uncommitted changes")
        # The copy the retro CLI loads (#770): a user-root install counts under
        # `[skills] user_roots`; an adapter with no profile is not probed.
        scope = self._skill_scope("retro")
        if (
            scope is not None
            and skill_locate.locate(self.workspace.paths.project, scope, RETRO_SKILL) is None
        ):
            self._skip_auto_retro(0, "skill-missing", epic_ref=slug)
            return RETRO_VERDICT_UNKNOWN

        task = StoryTask(story_key=f"{slug}-retrospective", epic=0)
        self.journal.append("retro-auto-start", epic=0, epic_ref=slug)
        # whole seconds: a filesystem with coarse timestamps still dates the doc
        # at or after the launch
        launched_ns = time.time_ns() // 1_000_000_000 * 1_000_000_000
        result: SessionResult | None = None
        raised: Exception | None = None
        try:
            result = self._run_session(task, role="retro", prompt=_retro_auto_prompt(slug), seq=1)
        except (RunStopped, RunPaused):
            raise
        except Exception as e:  # a failed retro, never a failed run
            raised = e
        errors, verdict = self._verify_retro_ticket(slug, result, launched_ns)
        if raised is not None:
            errors.insert(0, f"session raised {type(raised).__name__}")
        ok = not errors
        # Only a verified document is resolved again: a failed verification may be
        # the layout probe's own fault, which a second probe would raise.
        docs = [self._retro_doc(slug)] if ok else []
        if ok:
            self.journal.append(
                "retro-auto-finished", epic=0, epic_ref=slug, docs=[docs[0].name], verdict=verdict
            )
            gates.notify(
                self.policy,
                self.run_dir,
                f"{slug} retrospective done",
                f"retrospective written: {docs[0].name}; verdict: {verdict}",
            )
        else:
            verdict = RETRO_VERDICT_UNKNOWN
            extra = {} if raised is None else {"error": str(raised)}
            # Why the session did not complete (DW-644), diagnostic only.
            nc = None if result is None else noncompletion_verdict(result)
            lead = ""
            if nc is not None:
                extra["noncompletion"] = nc[0]
                lead = f"{nc[1]}; "
            self.journal.append("retro-auto-failed", epic=0, epic_ref=slug, errors=errors, **extra)
            gates.notify(
                self.policy,
                self.run_dir,
                "auto retrospective failed",
                f"{slug}: {lead}{'; '.join(errors)} — run /bmad-retrospective -H {slug} by hand",
            )
        self._settle_retro_tree(0, ok, docs, epic_ref=slug)
        return verdict

    # ---------------------------------------------------------------- pauses

    def _halt_pick(self, halt: WorkHalt) -> NoReturn:
        decision = halt.payload
        if not isinstance(decision, Halt):
            super()._halt_pick(halt)
        if decision.cause == HALT_BLOCKED_PLAN:
            self._pause_blocked_plan(decision)
        if decision.cause == HALT_HITL:
            self._pause_ticket_hitl(decision)
        if decision.cause == HALT_REFINE:
            self._pause_ticket_refine(decision)
        self._pause_ticket_pick(decision)

    def _resume_hint(self) -> str:
        return f"`bmad-loop resume {self.state.run_id}`"

    def _pause_ticket_hitl(self, halt: Halt) -> NoReturn:
        """The next ticket is a human-in-the-loop one: a person builds it (or pairs
        on it). Not registered, so a resume re-reads the tree and moves on once
        the ticket is in review or done."""
        self.journal.append("ticket-hitl-pause", ref=halt.key)
        reason = (
            f"{halt.key} is a hitl ticket — build it with a person in the loop, then "
            f"{self._resume_hint()}"
        )
        gates.notify(self.policy, self.run_dir, f"hitl ticket: {halt.key}", reason)
        raise RunPaused(reason, halt.stage, halt.key)

    def _pause_ticket_refine(self, halt: Halt) -> NoReturn:
        """The next ticket needs refining (bmad-agent-po) before a build can start."""
        self.journal.append("ticket-refine-pause", ref=halt.key)
        reason = f"{halt.detail} — refine it with bmad-agent-po, then {self._resume_hint()}"
        gates.notify(self.policy, self.run_dir, f"ticket needs refining: {halt.key}", reason)
        raise RunPaused(reason, halt.stage, halt.key)

    def _pause_ticket_pick(self, halt: Halt) -> NoReturn:
        """Every other pick halt: a refined plan checkpoint (named story file), an
        epic boundary, or the tree itself — and a resumed unit's stale binding
        (:meth:`_gate_stale_binding`). ``key`` "" (a tree fault) pauses with
        no story key. A ``find`` fault naming the plan checkpoint's story file
        pauses at ``ticket-tree`` with the fault instead."""
        if halt.cause == HALT_PLAN_CHECKPOINT:
            try:
                found = self.ticket_tree.find(halt.key)
            except TicketsError as e:
                self._pause_ticket_pick(
                    Halt("tree-fault", halt.key, halt.row, f"tickets.py {e.kind}: {e}")
                )
            reason = (
                f"approve story file {found.story_file or halt.key} — {halt.key} has a "
                f"plan checkpoint; then {self._resume_hint()}"
            )
        else:
            reason = f"{halt.detail} — then {self._resume_hint()}"
        if not self._quiet_pauses:  # the coordinator's admission probe holds instead
            self.journal.append(
                "ticket-pick-halt",
                ref=halt.key or None,
                cause=halt.cause,
                stage=halt.stage,
                detail=halt.detail,
            )
            gates.notify(self.policy, self.run_dir, f"tickets run paused: {halt.cause}", reason)
        raise RunPaused(reason, halt.stage, halt.key or None)

    def _pause_blocked_plan(self, halt: Halt) -> NoReturn:
        """A blocked plan this run did not park: record the ESCALATED wedge task
        resolve acts on (carrying the plan and the ticket binding), then pause. A
        ``find`` fault pauses at ``ticket-tree`` with no task recorded, as
        :meth:`_dispatch_ref` does: an unbound wedge task would re-drive unbound."""
        try:
            binding = ticket_binding(self.ticket_tree.find(halt.key))
        except TicketsError as e:
            self._pause_ticket_pick(
                Halt("tree-fault", halt.key, halt.row, f"tickets.py {e.kind}: {e}")
            )
        try:
            self._pause_wedged(
                halt.key,
                state_kind="blocked-plan",
                detail=halt.detail,
                spec_file=binding.plan,
            )
        except RunPaused:
            task = self.state.tasks.get(halt.key)
            if task is not None:
                task.ticket = binding
                self._save()
            raise
        raise AssertionError("_pause_wedged always raises")  # pragma: no cover

    # ------------------------------------------------------ checkpoint seam

    def _entry_checkpoint_flags(self, task: StoryTask) -> CheckpointFlags | None:
        """The flags the ticket carried when it was picked; None for an unbound
        task."""
        ticket = task.ticket
        if ticket is None:
            return None
        return CheckpointFlags(
            plan_checkpoint=ticket.plan_checkpoint,
            done_checkpoint=ticket.done_checkpoint,
            refined=ticket.refined,
        )

    def _plan_produced(self, task: StoryTask) -> bool:
        """Whether the bound plan is on disk at ``ready-for-dev`` or later, read in
        the active workspace (:meth:`_bound_plan`): under isolation leg 1 wrote it
        into the unit worktree only. A missing plan is not produced. A plan that is
        there but cannot be read stops the dispatch (:meth:`_plan_unreadable`):
        answering False would send another ``Halt after planning.`` leg onto
        planning work whose status nobody could read. An unrefined
        ``plan_checkpoint`` plan whose frontmatter does not parse stops it the
        same way; any other unit dispatches no halt leg either way, so its build
        meets the malformed plan instead."""
        plan = self._bound_plan(task)
        if plan is None:
            return False
        try:
            text = plan.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError) as e:
            self._plan_unreadable(task, plan, e)
        ticket = task.ticket
        if ticket is not None and ticket.plan_checkpoint and not ticket.refined:
            fault = frontmatter_fault(text)
            if fault is not None:
                self._plan_unreadable(task, plan, fault)
        return plan_planned(status_of(parse_frontmatter(text)))

    def _plan_unreadable(self, task: StoryTask, plan: Path, error: Exception | str) -> NoReturn:
        """The bound plan is on disk but cannot be read, before any session for
        this dispatch launched. A PENDING task has run nothing: pause at
        ``ticket-tree`` with the fault, as a ``find`` fault does, and the resume
        re-reads the plan. A DEV_RUNNING task escalates the way a failed restore
        patch does, stepping to DEV_VERIFY first: ``_escalate`` cannot leave
        DEV_RUNNING directly."""
        detail = f"ticket plan {plan} cannot be read: {error}"
        if task.phase == Phase.PENDING:
            self._pause_ticket_pick(Halt("tree-fault", task.story_key, None, detail))
        if task.phase == Phase.DEV_RUNNING:
            advance(task, Phase.DEV_VERIFY)
        self._escalate(task, detail)
        raise AssertionError("_escalate always raises")  # pragma: no cover

    def _schedule_complete(self) -> bool:
        """Whether the next pick would end the run. A tree that cannot be read
        answers False, so a done_checkpoint still fires."""
        return isinstance(self._tickets_source.decide(self._phases()), Skip)

    # ------------------------------------------------------- plan checkpoint

    def _drive_story(self, task: StoryTask, dev_resume: SessionResult | None = None) -> None:
        """The two-leg plan checkpoint of an unrefined ``plan_checkpoint`` ticket,
        as stories mode drives it through the checkpoint mixin.

        Leg 1 (``Halt after planning.``) latches ``plan_review_owed`` and
        journals ``plan-halt`` before its session runs; the verified
        ``ready-for-dev`` plan then pauses at ``plan-checkpoint``. The plan is
        left uncommitted: on resume, leg 2 re-dispatches ``ticket <ref>``, which
        build-auto routes on the plan's status before its clean-tree check, and
        the unit's squash carries the plan with the code. A plan review still
        owed when the code is written pauses before the commit.

        A refined ticket was approved before dispatch (the pick's
        ``plan-checkpoint`` pause), so it takes neither leg. ``dev_resume`` None
        is a fresh drive, not a replay of a session that already ran."""
        if dev_resume is None:
            # the dispatch gate first, so an `environment` pause writes neither the
            # latch nor its journal row (a passing probe is fresh for `_dev_phase`)
            self._gate_dispatch(task, "dev")
        if dev_resume is None and self._plan_halt_now(task):
            # Saved before the session, so a crash after it, a retry that moved the
            # plan on, or a session that overran the halt still owes the review.
            task.plan_review_owed = True
            self._save()
            self.journal.append(
                "plan-halt", story_key=task.story_key, spec_folder=self._initiative_rel()
            )
        if not self._dev_phase(task, resume_result=dev_resume):
            return
        if task.plan_checkpoint_pending:
            self._pause_plan_checkpoint(task)  # always raises RunPaused
        if task.plan_review_owed:
            self._pause_plan_review_owed(task)  # always raises RunPaused
        if gates.pause_after_spec(self.policy):
            gates.notify(
                self.policy,
                self.run_dir,
                f"spec ready for approval: {task.story_key}",
                f"review {self._operator_spec_path(task)}, then {self._resume_hint()}",
            )
            raise RunPaused(
                f"awaiting spec approval for {task.story_key}",
                PAUSE_SPEC_APPROVAL,
                task.story_key,
            )
        self._review_and_commit(task)

    def _initiative_rel(self) -> str:
        """The initiative folder relative to the project, as the ``plan-halt``
        row names its folder; "" when there is none."""
        folder = self.paths.initiative_folder
        if folder is None:
            return ""
        try:
            return folder.relative_to(self.paths.project).as_posix()
        except ValueError:
            return str(folder)

    # -------------------------------------------------------------- dispatch

    def _recorded_plan(self, ticket: TicketBinding) -> Path:
        """The binding's plan path, moved with a renamed project: ``find`` named
        it absolute under the launch-time project ``state.project`` keeps, so a
        resume after a project move reads it under the live project
        (:func:`~bmad_loop.runs.rebase_recorded_project_path`). A plan outside
        the recorded project is left as recorded."""
        return rebase_recorded_project_path(Path(ticket.plan), self.state, self.paths.project)

    def _bound_plan(self, task: StoryTask) -> Path | None:
        """The ticket's plan as ``find`` named it at pick time (moved with the
        project, :meth:`_recorded_plan`), re-anchored in the active workspace
        (the same path in place; the unit worktree's copy under isolation, but
        the one shared plan when the store is shared). A plan outside the
        project is left as recorded: under isolation the preflight refuses a
        tracked initiative folder outside the project
        (``tickets.store-topology``), since the mount re-anchors only what the
        project holds. None for a task with no binding."""
        ticket = task.ticket
        if ticket is None:
            return None
        plan = self._recorded_plan(ticket)
        if self.paths.in_shared_store(plan):
            return plan
        try:
            rel = plan.relative_to(self.paths.project)
        except ValueError:
            return plan
        return self.workspace.paths.project / rel

    def _finish_inflight(self) -> None:
        """Move each in-place unit's recorded plan paths with a renamed project
        before recovery reads them, as :meth:`_recorded_plan` moves the binding.
        An in-place ``spec_file`` / ``dispatched_spec_file`` is persisted absolute
        under the launch-time project, so a resume at ``REVIEW_VERIFY`` after a
        move would gate the review on a plan that is gone and retry forever. An
        isolated unit's paths are persisted relative to its mount and re-anchored
        by the base; a path outside the recorded project is left as recorded.
        The stale-binding gate asks only of a unit this run drives itself: a
        worker run's placeholder (`_inflight_owned_elsewhere`) is that worker's,
        and the coordinator re-adopts it before any binding of it is read."""
        for task in self.state.tasks.values():
            if task.terminal or task.worktree_path:
                continue
            for name in ("spec_file", "dispatched_spec_file"):
                recorded = getattr(task, name)
                if recorded:
                    live = rebase_recorded_project_path(
                        Path(recorded), self.state, self.paths.project
                    )
                    setattr(task, name, str(live))
        for task in self.state.tasks.values():
            if not task.settled and not self._inflight_owned_elsewhere(task):
                self._gate_stale_binding(task)
        super()._finish_inflight()

    def _gate_stale_binding(self, task: StoryTask) -> None:
        """Pause at ``ticket-tree`` (``binding-moved``), on resume and before an
        in-flight unit is driven, when its binding went stale while the run was
        paused: ``find`` of the recorded ref no longer names the recorded plan
        (moved with a renamed project, :meth:`_recorded_plan`), or the plan its
        dev leg verified is gone. ``tickets.py move`` renumbers the entry and
        moves its plan, so the driven unit would re-dispatch a ref the tree no
        longer holds and rewrite its plan at the old path.

        The detail names the ticket's new ref and plan when the live tree holds
        it (:meth:`_moved_to`), else the missing plan. Nothing is rebound or
        marked, so a resume after the move is undone drives the unit. A ``find``
        fault pauses at ``ticket-tree`` too: the gate fails closed. The plan's
        presence is asked only in :data:`PLAN_WRITTEN_PHASES`, and not of a
        worktree unit's plan outside the shared store, which lives in its mount."""
        binding = task.ticket
        if binding is None:
            return
        recorded = self._recorded_plan(binding)
        try:
            found = self.ticket_tree.find(binding.ref)
        except TicketsNoMatch as e:
            why = f"tickets.py find {binding.ref}: {e}"
        except TicketsError as e:
            self._pause_ticket_pick(
                Halt("tree-fault", task.story_key, None, f"tickets.py {e.kind}: {e}")
            )
        else:
            if not _same_file(Path(found.plan), recorded):
                why = f"{binding.ref} now names the plan {found.plan}"
            elif (fault := self._written_plan_fault(task, recorded)) is not None:
                why = fault
            else:
                return
        moved, search_fault = self._moved_to(binding, recorded)
        if moved is not None and moved.row.ref is not None:
            detail = (
                f"ticket {binding.ref} ({binding.title}) was moved while the run was paused: "
                f"{binding.ref} → {moved.row.ref}, plan {recorded} → {moved.plan}; "
                f"undo the move (the entry back at {binding.ref}, its plan at {recorded}) "
                "to drive this unit"
            )
        else:
            detail = (
                f"the bound plan of ticket {binding.ref} ({binding.title}) is missing: "
                f"{recorded} ({why}{search_fault}); restore the ticket and its plan "
                "to drive this unit"
            )
        self._pause_ticket_pick(Halt(HALT_BINDING_MOVED, task.story_key, None, detail))

    def _written_plan_fault(self, task: StoryTask, plan: Path) -> str | None:
        """Why ``task``'s verified plan cannot be found at ``plan``, or None when
        it is there or not yet owed (:meth:`_gate_stale_binding`). A plan that
        cannot be stat'ed reads as missing, with the error."""
        if task.phase not in PLAN_WRITTEN_PHASES or not task.spec_file:
            return None
        if task.worktree_path and not self.paths.in_shared_store(plan):
            return None
        try:
            plan.stat()
        except FileNotFoundError:
            return "the file is gone"
        except OSError as e:
            return f"cannot read it: {type(e).__name__}: {e}"
        return None

    def _moved_to(self, binding: TicketBinding, plan: Path) -> tuple[FindResult | None, str]:
        """The live ticket that holds ``binding``'s plan under another ref, or
        None: a ``status`` row of the same title whose ``find`` names a plan of
        the bound plan's file name (``tickets.py move`` renumbers the entry and
        keeps both). With None, the tree fault that cut the search short, as a
        clause of the halt detail ("" when there was none)."""
        try:
            view = self.ticket_tree.status()
            rows = [*view.tickets, *(view.backlog.tickets if view.backlog is not None else ())]
            for row in rows:
                if row.ref is None or row.ref == binding.ref or row.title != binding.title:
                    continue
                found = self.ticket_tree.find(row.ref)
                if Path(found.plan).name == plan.name:
                    return found, ""
        except TicketsError as e:
            return None, f"; the tree could not be searched for it: tickets.py {e.kind}: {e}"
        return None, ""

    def _plan_halt_now(self, task: StoryTask) -> bool:
        """Leg 1 of an unrefined ``plan_checkpoint``, read from the binding and the
        plan on disk before the session writes it — the one predicate the prompt's
        ``Halt after planning.`` and the env's ``BMAD_LOOP_PLAN_HALT`` share."""
        return self._plan_halt_leg(task, self._entry_checkpoint_flags(task))

    def _dev_thorough(self, task: StoryTask) -> bool:
        """``[tickets] thorough_review`` for a dev leg: the find row's risk."""
        ticket = task.ticket
        risk = ticket.risk if ticket is not None else ""
        return wants_thorough(self.policy.tickets.thorough_review, risk)

    def _review_thorough(self, task: StoryTask) -> bool:
        """``[tickets] thorough_review`` for a review leg: the plan's own ``risk``,
        which the build settles at or above the ticket's. A plan that sets no
        risk falls back to the find row's. A plan that cannot be read, or whose
        frontmatter does not parse, may have raised it unseen: the review reads
        it as ``high`` and journals ``ticket-plan-risk-unread``."""
        ticket = task.ticket
        risk = ticket.risk if ticket is not None else ""
        plan = self._bound_plan(task)
        if plan is not None:
            try:
                text = plan.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as e:
                fault: str | None = f"{type(e).__name__}: {e}"
            else:
                fault = frontmatter_fault(text)
            if fault is not None:
                self.journal.append(
                    "ticket-plan-risk-unread",
                    story_key=task.story_key,
                    plan=str(plan),
                    detail=fault,
                )
                risk = RISK_HIGH
            else:
                planned = parse_frontmatter(text).get("risk")
                if isinstance(planned, str) and planned.strip():
                    risk = planned
        return wants_thorough(self.policy.tickets.thorough_review, risk)

    def _dev_prompt(self, task: StoryTask, feedback: Path | None) -> str:
        """``ticket <ref>`` on every leg: build-auto resolves the ref with
        ``tickets.py find`` and routes an existing plan by its status, before its
        clean-tree check, so the ref alone resumes a planned, in-review or
        restored plan.

        * fresh — :func:`~bmad_loop.tickets_source.dispatch_invocation` (the line
          the dry-run prints): ``thorough`` per ``[tickets] thorough_review``,
          ``Halt after planning.`` on leg 1 of an unrefined plan checkpoint, then
          the clauses and, on a retry with parked work, its notice paragraph;
        * restore — the restored change is reviewed against the amended plan;
        * repair — the plan is re-opened, and the feedback file stays the last
          backticked token.

        The clauses follow the base order (board, environment claim, park last)
        and carry no backticks."""
        clauses = [
            c
            for c in (
                self._sprint_board_instruction(),
                self._environment_claim_instruction(),
                self._operator_park_instruction(),
            )
            if c
        ]
        tail = " ".join(clauses)
        ticket = task.ticket
        ref = ticket.ref if ticket is not None else task.story_key
        skill = self._dev_skill()
        if feedback is not None:
            self._reset_spec_for_repair(task)
            plan = self._bound_plan(task)
            return (
                f"/{skill} ticket {ref} — resume the autonomous dev session on its "
                f"in-progress plan at `{plan or task.spec_file or ref}`. The previous "
                f"session's work failed deterministic verification; repair the working "
                f"tree so verification passes without changing the plan's frozen intent "
                f"contract. Verification evidence is in `{feedback}`."
            ) + (f" {tail}" if tail else "")
        if task.restore_patch and task.spec_file:
            return (
                f"/{skill} ticket {ref} — resume review of the in-review plan: the "
                f"attempted change was restored onto the working tree after an "
                f"intent-gap resolution; review it against the amended plan."
            ) + (f" {tail}" if tail else "")
        line = dispatch_invocation(
            skill, ref, thorough=self._dev_thorough(task), plan_halt=self._plan_halt_now(task)
        )
        if tail:
            line += (" " if line.endswith(".") else " — ") + tail
        preserved = self._retry_preserve_notice(task)
        if preserved:
            line += f"\n\n{preserved}"
        return line

    def _usage_relaunch_prompt(self, task: StoryTask) -> str | None:
        """The kept-tree usage relaunch (DW-615): ``ticket <ref>`` routes the
        existing plan by its status before build-auto's clean-tree check, and the
        plan pointer plus the resume sentence tell the session to continue the
        kept partial work. The head is the fresh leg's
        :func:`~bmad_loop.tickets_source.dispatch_invocation` line, so the
        ``thorough`` selection and a plan checkpoint's ``Halt after planning.``
        stay in lock-step with ``BMAD_LOOP_PLAN_HALT``; a retry's parked-work
        notice follows in its own paragraph. None (roll back) unless the bound
        plan resolves as the trusted regular file the next attempt binds
        (:meth:`_dispatched_spec_for_attempt`). Neither re-opens nor marks the
        plan: a ``draft`` plan must still route to planning, and the plan is not
        re-armed (no rollback ran)."""
        plan = self._bound_plan(task)
        if plan is None or self._dispatched_spec_for_attempt(task) is None:
            return None
        clauses = [
            c
            for c in (
                self._sprint_board_instruction(),
                self._environment_claim_instruction(),
                self._operator_park_instruction(),
            )
            if c
        ]
        tail = " ".join(clauses)
        ticket = task.ticket
        ref = ticket.ref if ticket is not None else task.story_key
        head = dispatch_invocation(
            self._dev_skill(),
            ref,
            thorough=self._dev_thorough(task),
            plan_halt=self._plan_halt_now(task),
        )
        # After a full stop (``Halt after planning.``) the clause is its own
        # sentence; otherwise it hangs off the dispatch line by an em dash.
        lead = " Resume" if head.endswith(".") else " — resume"
        line = (
            f"{head}{lead} the autonomous dev session on its plan at `{plan}`. "
            f"{USAGE_RELAUNCH_RESUME}"
        ) + (f" {tail}" if tail else "")
        preserved = self._retry_preserve_notice(task)
        if preserved:
            line += f"\n\n{preserved}"
        return line

    def _review_prompt(self, task: StoryTask) -> str:
        """The follow-up review re-dispatches the same ticket (upstream routes a
        ``built`` or ``done`` plan to a fresh review pass), ``thorough`` per the
        plan's risk, with the base ledger sentence and clauses. The base pins
        ``"append"`` out of the whole prompt; nothing here spells it."""
        park = self._operator_park_instruction() if self._review_demotion_parks() else ""
        clauses = [
            c
            for c in (
                self._sprint_board_instruction(),
                self._board_handback_redirect(),
                self._environment_claim_instruction(),
                park,
            )
            if c
        ]
        tail = " ".join(clauses)
        ticket = task.ticket
        ref = ticket.ref if ticket is not None else task.story_key
        head = f"/{self._dev_skill('review')} ticket {ref}"
        if self._review_thorough(task):
            head += " thorough"
        return (
            f"{head} — do NOT modify, re-open, or rewrite existing deferred-work ledger "
            f"entries; the orchestrator owns their status and resolution."
        ) + (f" {tail}" if tail else "")

    def _sprint_board_instruction(self) -> str:
        """Tickets mode has no sprint board; the ticket plan's status is what the
        orchestrator owns instead. Build-auto marks its own plan ``blocked`` when it
        HALTs, so that is the one ``mark`` a session may run. Bare sentence,
        backtick-free, never the word the review seam bans."""
        return (
            "The ticket plan's status belongs to the orchestrator: never mark the "
            "ticket done, and do not run tickets.py mark except through "
            "build-auto's own HALT. The orchestrator marks the ticket done after its "
            "own verification."
        )

    def _board_handback_redirect(self) -> str:
        """Where a review that cannot finish the ticket goes: build-auto's own
        blocked HALT, which records the reason on the plan through ``mark``."""
        return (
            "If the ticket cannot be finished without a human decision, HALT with "
            "status blocked and say why. That is the hand-back channel."
        )

    def _operator_park_instruction(self) -> str:
        """The base park contract, worded for the ticket plan. "" when parking is
        off; the callers keep it last."""
        if not self._operator_park_enabled():
            return ""
        return (
            "If this ticket's acceptance criteria include actions only a HUMAN "
            "can perform outside the repo (buy a domain, publish a DNS record, "
            "grant an API key, click through a vendor console): complete every "
            "part an agent CAN do, commit it, then finalize the plan frontmatter "
            "to status: awaiting-operator and enumerate what is owed under an "
            "operator_actions: key — a YAML list of strings, one imperative "
            "instruction each, non-empty. The final Auto Run Result must also "
            "report the matching status: awaiting-operator. Never use the blocked "
            "status for this: blocked halts the whole run, and this ticket is "
            "finished as far as you can take it."
        )

    def _extra_session_env(
        self, task: StoryTask, role: str, label: str | None = None
    ) -> dict[str, str]:
        """Only ``BMAD_LOOP_PLAN_HALT``, on a primary dev session's plan-halt leg,
        so the adapter reads a ``ready-for-dev`` plan as that leg's success. The
        plan itself reaches the adapter as ``expected_spec``."""
        if label is None and role == "dev" and self._plan_halt_now(task):
            return {"BMAD_LOOP_PLAN_HALT": "1"}
        return {}

    def _expected_spec_for(self, task: StoryTask, prompt: str, label: str | None) -> str | None:
        """The bound plan, from attempt 1: ``find`` named it before launch, so the
        read-back never scans the initiative folder for another ticket's plan. A
        labeled workflow session owes its completion marker, not the plan."""
        del prompt
        plan = self._bound_plan(task)
        if label is not None or plan is None or not self._generic_dev():
            return None
        return str(plan)

    def _session_success_statuses(self, role: str, label: str | None) -> tuple[str, ...]:
        """A dev leg finishes its plan at ``built``; a review leaves it at
        ``built``, or ``done`` when a human accepted it first. A labeled workflow
        session, and the epic retrospective, keep the base contract."""
        if label is not None or role not in ("dev", "review"):
            return super()._session_success_statuses(role, label)
        if role == "review":
            return (verify.PLAN_BUILT, verify.PLAN_DONE)
        return (verify.PLAN_BUILT,)

    def _review_converged_statuses(self) -> frozenset[str]:
        """A review pass converges on the statuses that end a review session
        (``built``, or ``done`` on a plan a human accepted), so the two cannot
        drift: a review that finishes its plan at ``built`` is final, not a
        non-terminal pass that burns ``max_review_cycles`` and defers."""
        return frozenset(self._session_success_statuses("review", None))

    def _session_fallback_dirs(self, role: str, label: str | None) -> tuple[Path, ...]:
        """A build that cannot resolve its ticket HALTs into the initiative folder
        (``bmad-build-auto-result-*``), never into the plan: probe it there. The
        epic retrospective is not a build."""
        folder = self.workspace.paths.initiative_folder
        if label is not None or folder is None or role not in ("dev", "review"):
            return super()._session_fallback_dirs(role, label)
        return (folder,)

    def _dev_success_status(self) -> str:
        return verify.PLAN_BUILT

    def _harvest_success_statuses(self) -> frozenset[str]:
        """A build leaves its plan at ``built``; a follow-up pass on a plan a
        human already accepted finds it at ``done``. Both carry real findings."""
        return frozenset({verify.PLAN_BUILT, verify.PLAN_DONE})

    # ------------------------------------------------------------ ledger gates

    def _gate_binding(self, story_key: str) -> TicketBinding | None:
        """The binding a gate check reads the ticket's epic from: resolved at pick
        time (the gate runs before ``_loop`` registers the task), or the task's own
        on the restart arm — re-resolved there first when a crash left it unbound
        (:meth:`_rebind`), so its epic's tokens still gate it."""
        task = self.state.tasks.get(story_key)
        if task is not None and task.ticket is None and story_key not in self._picked:
            task.ticket = self._rebind(task)
            self._save()
        return self._picked.get(story_key) or (task.ticket if task is not None else None)

    def _refuse_gated_story(self, story_key: str) -> None:
        """The base gate check, with v6 story-key tokens resolved through the
        tickets' ``v6_key`` claims (:meth:`_partition_legacy`).

        The claims snapshot is cleared before and after every check, so each
        check reads the tree at most once and never answers from a previous
        check's tree. A tree that cannot be read for its claims pauses at
        :data:`PAUSE_STORY_GATE` exactly as an unreadable ledger does: it is the
        only evidence of which ticket a v6 token names, and degrading to "no
        ticket claims it" would still pause (as legacy), but under the wrong
        remedy. Raised from inside the base loop, before anything the caller
        does mutates the run."""
        self._gate_claims = None
        try:
            super()._refuse_gated_story(story_key)
        except TicketsV6KeyUnreadable as e:
            reason = (
                f"{e.path} cannot be read ({e.detail}), so the v6 story-key `gate:` "
                f"tokens in {self.paths.deferred_work.name} could not be resolved to "
                f"tickets and the gates protecting {story_key} could not be evaluated — "
                f"fix the file, then `bmad-loop resume {self.state.run_id}`"
            )
            if not self._quiet_pauses:  # the coordinator's admission probe holds instead
                self.journal.append("story-gate-unreadable", story_key=story_key, error=str(e))
                gates.notify(self.policy, self.run_dir, f"story gated: {story_key}", reason)
            raise RunPaused(reason, PAUSE_STORY_GATE, story_key) from e
        finally:
            self._gate_claims = None

    def _partition_legacy(
        self, entry: deferredwork.DWEntry
    ) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
        """``entry``'s v6 story-key tokens split into ``(resolved, unresolved)`` by
        :func:`deferredwork.partition_legacy_tokens` against this check's claims
        snapshot. The tree is read only when the entry carries such a token, so a
        ledger with none does no tree I/O."""
        tokens = deferredwork.legacy_story_tokens(entry)
        if not tokens:
            return (), ()
        if self._gate_claims is None:
            self._gate_claims = read_v6_key_entries(self.paths.initiative_folder)
        pairs = ((claim.key, claim.ref) for claim in self._gate_claims)
        return deferredwork.partition_legacy_tokens(tokens, pairs)

    def _resolved_gates(self, ref: str, story_key: str, binding: TicketBinding | None) -> bool:
        """Whether the ticket a v6 token resolved to (``ref``, in this check's
        claims snapshot) is ``story_key``'s. With a binding the claim's identity
        is compared — its epic folder and entry id — not its ref: the binding
        was resolved at pick time (and persisted for a resume), so an epic
        renumbered since gives the same ticket a new ``E.M`` in the snapshot,
        which would no longer match the picked ref and wave it through. With no
        binding only the ref can be compared."""
        if binding is None:
            return deferredwork.gates_ticket(ref, story_key, epic_id="", epic_slug="")
        claims = self._gate_claims or ()
        return any(c.ref == ref and c.names(binding.epic_slug, binding.id) for c in claims)

    def _gate_hits(self, entry: deferredwork.DWEntry, story_key: str) -> list[str]:
        """Ticket-grammar tokens that gate ``story_key``: its ref, its epic's id or
        its epic's folder (:func:`deferredwork.gates_ticket`). With no binding only
        the ref arm can match. Then the v6 story-key tokens one ticket's ``v6_key``
        claims, when that ticket is ``story_key``'s (:meth:`_resolved_gates`) —
        each the token as the author wrote it, annotated with the ticket it
        resolved to (``3-2 (`v6_key` of 1.1)``)."""
        # Claims first: a fault reading them for THIS entry pauses before this
        # entry's rebind below. An earlier entry's check may already have rebound.
        resolved, _ = self._partition_legacy(entry)
        binding = self._gate_binding(story_key)
        epic_id = binding.epic_id if binding is not None else ""
        epic_slug = binding.epic_slug if binding is not None else ""
        hits = [
            token
            for token in deferredwork.gates(entry, grammar="ticket").tokens
            if deferredwork.gates_ticket(token, story_key, epic_id=epic_id, epic_slug=epic_slug)
        ]
        hits += [
            f"{token} (`v6_key` of {ref})"
            for token, ref in resolved
            if self._resolved_gates(ref, story_key, binding)
        ]
        return hits

    def _legacy_gate_tokens(self, entry: deferredwork.DWEntry) -> tuple[str, ...]:
        """The v6 story-key tokens no single ticket's ``v6_key`` claims."""
        return self._partition_legacy(entry)[1]

    def _legacy_gate_clause(
        self, story_key: str, legacy: list[tuple[str, tuple[str, ...]]], ledger_name: str
    ) -> str:
        named = ", ".join(f"{dw_id} (gate: {', '.join(tokens)})" for dw_id, tokens in legacy)
        return (
            f"{named} in {ledger_name} declare v6 story-key gate tokens that no single "
            f"ticket's `v6_key` claims (none does, or more than one), so no ticket ref "
            f"matches them and {story_key} cannot be shown free of them — rewrite the "
            f"tokens as ticket refs (`E.M`, an epic id or `epic-<slug>`), or as the "
            f"full v6 key of one ticket, or close the entry"
        )

    def _dispatched_spec_for_attempt(self, task: StoryTask) -> str | None:
        """The bound plan when it is on disk at dispatch, as the canonical regular
        file — a fresh ticket has none yet and launches unbound."""
        plan = self._bound_plan(task)
        if plan is None:
            return None
        try:
            if plan.is_symlink():
                return None
            resolved = plan.resolve(strict=True)
            if not resolved.is_file() or not verify.spec_within_roots(
                resolved, self.workspace.paths
            ):
                return None
            return str(resolved)
        except (OSError, RuntimeError, ValueError):
            return None

    def _requires_dispatched_spec_snapshot(self, task: StoryTask, prompt: str) -> bool:
        """``ticket <ref>`` routes on an existing plan, so any plan on disk is
        input the session will mutate: it must launch with a recoverable snapshot.
        A plan whose presence cannot be read fails closed."""
        del prompt
        plan = self._bound_plan(task)
        if plan is None:
            return False
        try:
            return plan.exists() or plan.is_symlink()
        except OSError:
            return True

    def _record_dev_spec(self, task: StoryTask, result_json: dict | None) -> None:
        """Record the bound plan — known before launch — never the session's
        claim, and never a fallback result. No-op once set or while the plan is
        absent (a pre-plan HALT)."""
        del result_json
        if task.spec_file:
            return
        plan = self._bound_plan(task)
        if plan is not None and plan.is_file():
            task.spec_file = str(plan)

    def _harvest_spec_path(self, task: StoryTask, result_json: dict | None) -> Path | None:
        """The bound plan verification accepts, when the result names a file."""
        if not result_mapping(result_json).get("spec_file"):
            return None
        return self._bound_plan(task)

    # ---------------------------------------------------------------- verify

    def _verify_dev_artifacts(self, task: StoryTask, result_json: dict | None):
        """:func:`~bmad_loop.verify.verify_dev_tickets` against the bound plan. The
        adapter's ``plan_halt`` marker is latched on the task, as stories mode
        does, and switches the gate to the ``ready-for-dev`` plan."""
        plan = self._bound_plan(task)
        ticket = task.ticket
        if plan is None or ticket is None:
            return VerifyOutcome.escalate(
                f"ticket unit {task.story_key} has no ticket binding to verify against"
            )
        plan_halt = bool(result_mapping(result_json).get("plan_halt"))
        task.plan_checkpoint_pending = plan_halt
        outcome = verify.verify_dev_tickets(
            task,
            self.workspace.paths,
            result_json,
            plan=plan,
            # every dispatched row has an id: backlog rows (no id) never dispatch
            ticket_id=ticket.id or ticket.ref,
            plan_halt=plan_halt,
            operator_park=self._operator_park_enabled(),
            engine_written=self._harvest_gate_exclude(task),
        )
        # A plan-halt leg waives the proof-of-work gate (it wrote no code). The
        # waiver leaves one row per attempt once every other gate passed, as in
        # stories mode; `zero_diff` observes the skipped gate, never feeds it.
        if plan_halt and outcome.ok and not self._plan_halt_waiver_recorded(task):
            self.journal.append(
                "plan-halt-proof-of-work-skipped",
                story_key=task.story_key,
                attempt=task.attempt,
                generation=task.generation,
                zero_diff=outcome.plan_halt_zero_diff,
            )
        return outcome

    def _plan_halt_waiver_recorded(self, task: StoryTask) -> bool:
        """Whether this attempt's proof-of-work waiver is already journaled (a
        replayed verify of the same leg)."""
        return any(
            entry.get("kind") == "plan-halt-proof-of-work-skipped"
            and entry.get("story_key") == task.story_key
            and entry.get("attempt") == task.attempt
            and entry.get("generation", 0) == task.generation
            for entry in self.journal.entries()
        )

    def _run_verify_commands_after_dev(self, task: StoryTask, result_json: dict | None) -> bool:
        # a plan-halt leg produced only the plan: nothing to build or test yet.
        return not bool(result_mapping(result_json).get("plan_halt"))

    def _reset_spec_for_review(self, task: StoryTask) -> SpecSnapshot | None:
        """The base strip and snapshot, plus the plan status the review entered at
        (the snapshot's), which :meth:`_verify_review` holds the review to."""
        snapshot = super()._reset_spec_for_review(task)
        if snapshot is not None:
            self._review_entered[task.story_key] = snapshot.fm_status
        else:
            self._review_entered.pop(task.story_key, None)
        return snapshot

    def _verify_review(self, task: StoryTask):
        """:func:`~bmad_loop.verify.verify_review_tickets`, held to the plan status
        the review entered at. A replayed review (no launch this process) or an
        unreadable launch snapshot assumes ``built``, the status every dev leg
        leaves: a plan a human had already marked ``done`` then retries once,
        visibly, and the next launch records ``done``."""
        outcome = verify.verify_review_tickets(
            task,
            self.workspace.paths,
            self.policy,
            entered_status=self._review_entered.get(task.story_key, verify.PLAN_BUILT),
            operator_park=self._operator_park_enabled(),
            on_results=self._review_command_sink(task),
            on_probes=self._review_probe_sink(task),
            reuse=self._review_reuse_request(task),
        )
        if outcome.ok:
            self._accept_review_artifact_source(task)
        return outcome

    # ------------------------------------------------- plan status and board

    def _workspace_ticket_tree(self) -> TicketTreeLike:
        """The tree that owns the active workspace's plans: the run's own in
        place, one built for the unit worktree's project under isolation (its
        ``find`` names the worktree's copy of the plan). A mount's tree is pinned
        to ``state.initiative`` with no folder even on a chained run: the mount's
        config names the child as its active initiative."""
        project = self.workspace.paths.project
        if project == self.paths.project:
            return self.ticket_tree
        return self._ticket_tree_factory(project, self.state.initiative or None, folder=None)

    def _spec_status_write(
        self,
        task: StoryTask,
        spec: Path,
        target: str,
        reason: SpecWriteReason,
        *,
        confine_root: Path,
    ) -> bool:
        """Every engine status write lands on the bound plan through
        ``TicketTree.mark`` with its plan-transition reason
        (:data:`PLAN_WRITE_REASONS`), or is refused: nothing else writes a plan's
        ``status`` in tickets mode.

        Refused, with ``ticket-status-write-refused`` journaled and nothing
        written: a ``(reason, target)`` pair with no plan-transition reason — a
        salvage to ``done`` (salvage lands a plan at ``built`` only), a reconcile
        from the session's own prose, an adoption park (the park conversion owns
        ``awaiting-operator``) — and a write to anything but the bound plan. A mapped write that ``mark`` refuses
        or cannot make raises its ``TicketsError``, as the base writer's faults
        do. Returns whether the plan changed."""
        del confine_root
        plan_reason = PLAN_WRITE_REASONS.get((reason, target))
        plan = self._bound_plan(task)
        ticket = task.ticket
        if plan_reason is None:
            why = "no-plan-reason"
        elif plan is None or ticket is None:
            why = "unbound"
        elif not _same_file(spec, plan):
            why = "not-bound-plan"
        else:
            mark = self._workspace_ticket_tree().mark(
                ticket.ref,
                target,
                reason=plan_reason,
                expected_plan=plan,
                journal=self.journal,
            )
            return mark.outcome == "written"
        self.journal.append(
            "ticket-status-write-refused",
            story_key=task.story_key,
            site=reason,
            target=target,
            cause=why,
        )
        raise SpecStatusWriteRefused(reason, target, why)

    def _commit_message(self, task: StoryTask) -> str:
        """The base message plus the git trailers that tie the unit's commit to
        its ticket: ``Bmad-Ticket: <ref>`` and ``Bmad-Plan: <plan>``, the plan
        relative to the code checkout (omitted when it lies outside it). They
        join a trailer block the message already ends with (a template's
        ``Signed-off-by:``), else open one. An unbound task gets the base
        message."""
        message = super()._commit_message(task)
        ticket = task.ticket
        if ticket is None:
            return message
        trailers = [f"Bmad-Ticket: {ticket.ref}"]
        try:
            plan = self._recorded_plan(ticket).resolve().relative_to(self.paths.repo_root.resolve())
        except (OSError, RuntimeError, ValueError):
            plan = None
        if plan is not None:
            trailers.append(f"Bmad-Plan: {plan.as_posix()}")
        return _with_trailers(message, trailers)

    def _unit_branch_epic(self, task: StoryTask) -> str | None:
        """The ticket's epic slug, so a unit branch reads
        ``bmad-loop/<run>/<epic-slug>/<ref>``; None for an unbound task."""
        ticket = task.ticket
        if ticket is None or not ticket.epic_slug:
            return None
        return ticket.epic_slug

    def _terminal_plan_write(self, task: StoryTask) -> _PlanUndo | _PlanLeftMarked | None:
        """The ticket's terminal write on the bound plan, inside the commit
        window, for a store tracked inside the code checkout (T1): the marked plan
        rides the unit's own squash and reaches the target branch only with the
        code it describes — never before: ``next`` unblocks a done ticket's
        dependents. A shared store (T2–T4, T6) is written after the code lands
        instead (:meth:`_latch_post_landing_writes`), so nothing is written here.

        * A park (``task.operator_actions`` latched): the session's
          ``awaiting-operator`` plan becomes ``mark <ref> blocked --blocked
          "awaiting operator: <actions>"`` (reason ``park``), whatever
          ``mark_done`` says — never ``done``: the human still owes the actions.
        * Otherwise the orchestrator's acceptance, under ``[tickets] mark_done =
          "auto"``: ``mark <ref> done`` (reason ``accept``). Nothing is written
          under ``"never"`` (the plan stays ``built`` for a person to accept).

        Nothing is written for an unbound task, or for a plan already at the
        target (a no-op mark). A failed mark puts back whatever it may have
        written, then pauses at ``ticket-tree`` with the task still COMMITTING, so
        a resume re-drives the window and marks again.

        Returns the token :meth:`_undo_terminal_plan_write` takes: the in-memory
        pre-image (:class:`_PlanUndo`) when this window wrote the mark; a
        :class:`_PlanLeftMarked` when the mark is a no-op on a plan marked since
        the COMMITTING save (e.g. by an interrupted earlier window) — that save's
        latch (``ticket_premark_status`` / ``ticket_premark_digest``, from
        :meth:`_latch_post_landing_writes`) read another status, and the plan's
        bytes no longer match its digest — so a commit failure names the plan
        left marked instead of reading as a plain commit failure; else None (a
        plan at the target before the window, a legacy state with no latch, or
        a mark HEAD already carries — :meth:`_head_carries`)."""
        plan = self._bound_plan(task)
        ticket = task.ticket
        if plan is None or ticket is None or self.paths.shared_store is not None:
            return None
        parked = bool(task.operator_actions)
        if not parked and self.policy.tickets.mark_done != "auto":
            return None
        try:
            preimage = plan.read_bytes() if plan.is_file() else None
        except OSError as e:
            self._pause_mark_done(task, f"cannot read {plan}: {e}", parked=parked)
        undo = _PlanUndo(plan, preimage)
        tree = self._workspace_ticket_tree()
        try:
            if parked:
                mark = tree.mark(
                    ticket.ref,
                    "blocked",
                    reason="park",
                    expected_plan=plan,
                    blocked=operator_park_reason(task.operator_actions),
                    journal=self.journal,
                )
            else:
                mark = tree.mark(
                    ticket.ref, "done", reason="accept", expected_plan=plan, journal=self.journal
                )
        except TicketsError as e:
            detail = f"tickets.py {e.kind}: {e}"
            if _bytes_or_none(plan) != preimage:
                if unrestored := self._undo_terminal_plan_write(task, undo):
                    detail = f"{detail}; {unrestored}"
            self._pause_mark_done(task, detail, parked=parked)
        if mark.outcome == "written":
            return undo
        target = "blocked" if parked else verify.PLAN_DONE
        before = task.ticket_premark_status
        digest = task.ticket_premark_digest
        if (
            digest
            and before != target
            and preimage is not None
            and hashlib.sha256(preimage).hexdigest() != digest
        ):
            try:
                if self._head_carries(plan):
                    return None
            except (verify.GitError, OSError, ValueError) as e:
                return _PlanLeftMarked(plan, target, before, head_fault=str(e))
            return _PlanLeftMarked(plan, target, before)
        return None

    def _head_carries(self, plan: Path) -> bool:
        """Whether HEAD already holds ``plan`` as it reads on disk: a host lost
        after ``finalize_commit`` made the squash and before the DONE save leaves
        the mark committed, and a replayed commit that fails keeps that HEAD, so
        the mark is no orphan. Compared as git counts sameness (clean-filtered
        blob ids), so a CRLF checkout of the committed plan still matches."""
        root = self.workspace.root
        rel = plan.relative_to(root).as_posix()
        committed = verify.revision_blob_oids(root, "HEAD", (rel,)).get(rel)
        return committed is not None and committed == verify.git_normalized_blob_oid(
            root, rel, plan
        )

    def _undo_terminal_plan_write(self, task: StoryTask, undo: object | None) -> str | None:
        """Put the plan back to its pre-mark bytes through
        :meth:`~bmad_loop.tickettree.TicketTree.restore_preimage`, which journals
        ``ticket-plan-restored`` with its outcome either way. A failed restore is
        never a raise out of the commit window's failure arm: it is returned, so
        the escalation (or pause) names the plan left marked for a commit that
        does not exist instead of reading as a plain commit failure.

        A :class:`_PlanLeftMarked` token restores nothing — no pre-image bytes
        survived whatever marked the plan since the COMMITTING save — and returns
        the detail that names the plan and asks the operator to restore it by
        hand."""
        del task
        if isinstance(undo, _PlanLeftMarked):
            if undo.head_fault:
                return (
                    f"{undo.plan} reads {undo.target}, not the {undo.before!r} the "
                    "COMMITTING save latched — marked since, e.g. by an interrupted "
                    f"commit window — and HEAD could not be read for it ({undo.head_fault}); "
                    f"if HEAD does not carry it at {undo.target}, restore it by hand "
                    "before resuming"
                )
            return (
                f"{undo.plan} reads {undo.target}, not the {undo.before!r} the COMMITTING "
                "save latched — marked since, e.g. by an interrupted commit window — and "
                f"is left {undo.target} for a commit that does not exist; restore it by "
                "hand before resuming"
            )
        if not isinstance(undo, _PlanUndo):
            return None
        try:
            self._workspace_ticket_tree().restore_preimage(undo.plan, undo.data, self.journal)
        except (TicketsError, OSError) as e:
            return (
                f"{undo.plan} could not be put back to its pre-mark bytes ({e}) and may "
                "still carry the mark; restore it before resuming"
            )
        return None

    def _pause_mark_done(self, task: StoryTask, detail: str, *, parked: bool = False) -> NoReturn:
        what = "parking" if parked else "marking"
        target = "blocked" if parked else "done"
        reason = (
            f"{what} {task.story_key} {target} failed ({detail}) — the unit is verified "
            f"but not committed; fix the ticket tree, then {self._resume_hint()}"
        )
        gates.notify(self.policy, self.run_dir, f"mark {target} failed: {task.story_key}", reason)
        raise RunPaused(reason, PAUSE_TICKET_TREE, task.story_key)

    # ------------------------------------------- shared store: after landing

    def _latch_post_landing_writes(self, task: StoryTask) -> None:
        """For a shared store (T2–T4, T6: no code checkout carries the plan, so the
        unit's commit cannot), latch the ticket's terminal mark on ``task`` in the
        COMMITTING save — the same choice :meth:`_terminal_plan_write` makes for
        T1: a park's ``blocked`` reason (``ticket_park_pending``), else ``done``
        under ``mark_done = "auto"`` (``ticket_done_pending``), else no mark. Under
        ``"never"`` a store with its own repository (T3/T4) still latches the
        commit of the ``built`` plan the session wrote there
        (``ticket_commit_pending``), which a T1 unit's own commit carries. All
        three fields are assigned every time, so a re-armed unit never carries a
        stale latch into its next commit. Journals ``ticket-mark-latched``, and
        ``store-unversioned`` (once per run) for a store without a repository
        (T2/T6) — here, not only when a mark lands, since under ``"never"`` it
        latches nothing and the session's ``built`` plan lives on disk alone.

        For a T1 store (tracked in the code checkout) the window marks the plan
        itself; what is latched instead is the bound plan's pre-window status and
        the sha256 of its bytes (``ticket_premark_status`` /
        ``ticket_premark_digest``), so a resumed window can tell a plan marked
        since that save (e.g. by an interrupted window) from one already at the
        target (:meth:`_terminal_plan_write`). Both are assigned every time too —
        cleared for a shared store, an unbound task, no mark owed (``"never"``,
        not parked), or a plan that cannot be read (the window's own read or mark
        pauses on that fault)."""
        task.ticket_premark_status = ""
        task.ticket_premark_digest = ""
        if self.paths.shared_store is None:
            self._latch_premark(task)
            return
        if task.ticket is None:
            return
        parked = bool(task.operator_actions)
        accept = not parked and self.policy.tickets.mark_done == "auto"
        topology = self.store_topology
        versioned = topology is not None and topology.store_repo is not None
        if topology is not None and not versioned:
            self._note_store_unversioned(topology)
        task.ticket_park_pending = operator_park_reason(task.operator_actions) if parked else ""
        task.ticket_done_pending = accept
        task.ticket_commit_pending = not parked and not accept and versioned
        self._journal_latch(task)

    def _latch_premark(self, task: StoryTask) -> None:
        """Set the T1 pre-window latch (:meth:`_latch_post_landing_writes`) when
        the window will mark the bound plan; leave it cleared otherwise."""
        plan = self._bound_plan(task)
        if plan is None or task.ticket is None:
            return
        if not task.operator_actions and self.policy.tickets.mark_done != "auto":
            return
        try:
            data = plan.read_bytes()
            status = status_of(parse_frontmatter(data.decode("utf-8-sig")))
        except (OSError, UnicodeDecodeError):
            return
        task.ticket_premark_status = status
        task.ticket_premark_digest = hashlib.sha256(data).hexdigest()

    def _journal_latch(self, task: StoryTask) -> None:
        target = self._post_landing_target(task)
        if target:
            self.journal.append("ticket-mark-latched", story_key=task.story_key, target=target)

    @staticmethod
    def _post_landing_target(task: StoryTask) -> str:
        if task.ticket_park_pending:
            return "blocked"
        if task.ticket_done_pending:
            return verify.PLAN_DONE
        return verify.PLAN_BUILT if task.ticket_commit_pending else ""

    def _store_publishes_harvest_carry(self, task: StoryTask, *, terminal_composite: bool) -> bool:
        """True for the terminal composite of a ticket that owes a post-landing
        write (:meth:`_post_landing_target` non-empty, DW-570): ``worktree_flow``
        runs the harvested carry, then :meth:`_land_post_landing_writes` →
        :meth:`_commit_marked_plan`, the latched and retried publisher of the plan
        plus the ledger when the task wrote to it. A carry commit first would take
        the ledger out of that commit and trade its retry for a best-effort one.
        An isolated defer and the resume replay owe no post-landing write, so the
        carry commits those itself."""
        return terminal_composite and bool(self._post_landing_target(task))

    def _land_post_landing_writes(self, task: StoryTask) -> None:
        """Make the latched mark now that the unit's code is on the target: on the
        run's own tree (the main checkout's view of the shared store) and the plan
        ``find`` named at pick time — ``mark <ref> blocked --blocked <reason>``
        (reason ``park``) or ``mark <ref> done`` (reason ``accept``), no mark for a
        commit-only latch (``built``) — then commit the plan in the store's own
        repository, clear the latch and save. A replay after a crash past the mark
        is the chokepoint's no-op. A mark that fails is a repair write: it raises
        ``RunPaused`` at ``ticket-tree`` with the latch kept, so the resume marks
        again (:meth:`_replay_post_landing_writes`)."""
        target = self._post_landing_target(task)
        if not target:
            return
        ticket = task.ticket
        if ticket is None:
            self._pause_post_landing_mark(task, target, "the unit has no ticket binding")
        plan = self._recorded_plan(ticket)
        try:
            if target == verify.PLAN_BUILT:
                pass  # commit-only: the session's own `built` write is the change
            elif task.ticket_park_pending:
                self.ticket_tree.mark(
                    ticket.ref,
                    "blocked",
                    reason="park",
                    expected_plan=plan,
                    blocked=task.ticket_park_pending,
                    journal=self.journal,
                )
            else:
                self.ticket_tree.mark(
                    ticket.ref, "done", reason="accept", expected_plan=plan, journal=self.journal
                )
        except TicketsError as e:
            self._pause_post_landing_mark(task, target, f"tickets.py {e.kind}: {e}")
        if not self._commit_marked_plan(task, target):
            return  # latch kept: a resume marks (a no-op) and commits again
        task.ticket_done_pending = False
        task.ticket_park_pending = ""
        task.ticket_commit_pending = False
        self._save()

    def _commit_marked_plan(self, task: StoryTask, target: str) -> bool:
        """Commit the plan just marked ``target`` in a store with its own
        repository (T3/T4) — with the deferred-work ledger when the task wrote to
        it — through :class:`~bmad_loop.ticketstore.StoreCommitter`, as ``chore(
        tickets): <ref> <target> [bmad-loop <run>]`` with the code trailers. An
        unversioned store (T2/T6) has nothing to commit and journals
        ``store-unversioned`` once per run.

        Bookkeeping, never a pause: the mark on disk is what ``next`` reads. A
        failed commit journals ``store-commit-failed``, a staged foreign version
        of a path ``store-commit-foreign-dirt``; both return False so the caller
        keeps the latch and a resume commits again."""
        topology = self.store_topology
        ticket = task.ticket
        if topology is None or topology.per_worktree() or ticket is None:
            return True
        if topology.store_repo is None:
            self._note_store_unversioned(topology)
            return True
        paths = [self._recorded_plan(ticket)]
        if task.harvested_deferrals or task.story_closes_intended:
            paths.append(self.paths.deferred_work)
        return self._store_commit(
            topology.store_repo,
            task.story_key,
            paths,
            f"chore(tickets): {ticket.ref} {target} [bmad-loop {self.state.run_id}]",
            code_commit=self._landed_code_commit(task),
            code_baseline=task.baseline_commit,
        )

    def _store_commit(
        self,
        store_repo: Path,
        key: str,
        paths: list[Path],
        message: str,
        *,
        code_commit: str | None,
        code_baseline: str | None = None,
    ) -> bool:
        """One :class:`~bmad_loop.ticketstore.StoreCommitter` commit, journaled
        under ``key`` (``store-committed``, ``store-commit-foreign-dirt`` or
        ``store-commit-failed``); True when nothing is left owed."""
        committer = ticketstore.StoreCommitter(store_repo, self.paths.repo_root)
        try:
            result = committer.commit(
                key, paths, message, code_commit=code_commit, code_baseline=code_baseline
            )
        except ticketstore.StoreCommitError as e:
            self.journal.append("store-commit-failed", story_key=key, error=str(e))
            return False
        if result.foreign:
            self.journal.append(
                "store-commit-foreign-dirt", story_key=key, count=len(result.foreign)
            )
            return False
        self.journal.append("store-committed", story_key=key, commit=result.sha)
        return True

    def _note_store_unversioned(self, topology: ticketstore.StoreTopology) -> None:
        """Journal ``store-unversioned`` once per run: an unversioned store's marks
        live on disk only, with no history to recover them from."""
        if self._unversioned_noted is None:
            self._unversioned_noted = any(
                e.get("kind") == "store-unversioned" for e in self.journal.entries()
            )
        if not self._unversioned_noted:
            self.journal.append("store-unversioned", layout=topology.layout)
            self._unversioned_noted = True

    def _settle_retro_tree(
        self, epic: int, ok: bool, docs: list[Path], *, epic_ref: str | None = None
    ) -> None:
        """A store with its own repository (T3/T4) commits the retro document
        there first (``chore(retro): <slug> retrospective``). The code checkout is
        then settled as the base does; the store repository's own dirt never pauses
        the run — humans edit planning beside it. Journaled under the retro
        session's key, ``<slug>-retrospective``.

        A store commit that fails (``store-commit-failed`` /
        ``store-commit-foreign-dirt``) pauses at ``epic-boundary`` before a closure
        is recorded: nothing else would retry it, so the resume re-enters the
        boundary and ``already-done`` commits the document again
        (:meth:`_retro_doc_uncommitted` reads the store repository too)."""
        topology = self.store_topology
        if ok and docs and topology is not None and topology.store_repo is not None:
            label = epic_ref or f"epic {epic}"
            try:
                head: str | None = verify.rev_parse_head(self.paths.repo_root)
            except verify.GitError:
                head = None  # the trailer is provenance; the commit still lands
            if not self._store_commit(
                topology.store_repo,
                f"{label}-retrospective",
                list(docs),
                f"chore(retro): {label} retrospective [bmad-loop {self.state.run_id}]",
                code_commit=head,
            ):
                reason = (
                    f"{label} boundary — its retrospective is not committed in "
                    f"{topology.store_repo} (see the journal's store-commit-failed / "
                    "store-commit-foreign-dirt rows); commit or unstage the store's own "
                    f"changes to it, then {self._resume_hint()}"
                )
                gates.notify(self.policy, self.run_dir, "retro store commit owed", reason)
                raise RunPaused(reason, PAUSE_EPIC_BOUNDARY, label)
        super()._settle_retro_tree(epic, ok, docs, epic_ref=epic_ref)

    def _replay_post_landing_writes(self) -> None:
        """On resume, make every latched mark whose code had landed when the host
        stopped: a DONE or AWAITING_OPERATOR unit, in place (its commit is on the
        target) or merged back (``isolated_ledger_carried``: the merge-back
        returned; a terminal unit whose merge-back was lost has just been merged by
        :meth:`~bmad_loop.engine.Engine._replay_unlatched_ledger_carries`, which
        marks it there). A unit still in flight marks after its own landing.
        Journals ``resume-ticket-mark`` per replayed mark."""
        for task in list(self.state.tasks.values()):
            if target := self._landed_mark_owed(task):
                self.journal.append("resume-ticket-mark", story_key=task.story_key, target=target)
                self._land_post_landing_writes(task)

    def _landed_mark_owed(self, task: StoryTask) -> str:
        """The latched mark ``task`` still owes although its code has landed — a
        DONE or AWAITING_OPERATOR unit, in place or merged back — or ""."""
        target = self._post_landing_target(task)
        if not target or task.phase not in (Phase.DONE, Phase.AWAITING_OPERATOR):
            return ""
        if task.worktree_path and not task.isolated_ledger_carried:
            return ""
        return target

    def _settle_owed_store_commits(self) -> None:
        """Retry, before the run can finish, every mark and store commit a landed
        unit still owes. A store commit that fails mid-run keeps its latch and the
        run goes on, but a run recorded ``finished`` refuses ``resume``, so nothing
        would retry it after. Journals ``run-end-ticket-mark`` per retried mark; one
        still owed pauses at ``ticket-tree`` (``store-commit-owed``), so the run stays
        resumable and the resume retries it (:meth:`_replay_post_landing_writes`);
        ``store-commit-owed`` is journaled per unit still owing."""
        for task in list(self.state.tasks.values()):
            if target := self._landed_mark_owed(task):
                self.journal.append("run-end-ticket-mark", story_key=task.story_key, target=target)
                self._land_post_landing_writes(task)
        owed = [t.story_key for t in self.state.tasks.values() if self._landed_mark_owed(t)]
        if not owed:
            return
        topology = self.store_topology
        repo = topology.store_repo if topology is not None else None
        for key in owed:
            self.journal.append("store-commit-owed", story_key=key)
        reason = (
            f"the store commit of {', '.join(owed)} is still owed in {repo} (see the "
            "journal's store-commit-failed / store-commit-foreign-dirt rows) — commit or "
            f"unstage the store's own changes to those paths, then {self._resume_hint()}"
        )
        gates.notify(self.policy, self.run_dir, "store commit owed", reason)
        raise RunPaused(reason, PAUSE_TICKET_TREE, owed[0])

    def _pause_post_landing_mark(self, task: StoryTask, target: str, detail: str) -> NoReturn:
        what = "parking" if target == "blocked" else "marking"
        reason = (
            f"{what} {task.story_key} {target} failed after its code landed ({detail}) — "
            f"the mark is still owed; fix the ticket tree, then {self._resume_hint()}"
        )
        gates.notify(self.policy, self.run_dir, f"mark {target} failed: {task.story_key}", reason)
        raise RunPaused(reason, PAUSE_TICKET_TREE, task.story_key)

    def _apply_adoption(self, task: StoryTask) -> None:
        """An adopted kept branch (``resolve --adopt-branch``) is the orchestrator's
        acceptance. For a shared store the plan is never written before the code
        lands, so the acceptance is latched (``ticket_done_pending``) and made after
        the merge-back like a commit's; an adoption that owes operator actions is
        refused as it is for T1 (the park conversion owns those). A per-checkout
        store keeps the base adoption, which marks the mount's plan in the window."""
        if self.paths.shared_store is None or task.ticket is None:
            super()._apply_adoption(task)
            return
        if task.operator_actions:
            self._escalate(
                task,
                f"cannot adopt {task.story_key}: it owes operator actions, and an "
                "adoption only accepts a ticket",
            )
            return
        task.ticket_park_pending = ""
        task.ticket_done_pending = True
        task.ticket_commit_pending = False
        self._journal_latch(task)
        self._save()

    def _park_record_fields(self, task: StoryTask) -> dict[str, str]:
        """A ticket park's record names its source and ref, so ``bmad-loop
        confirm`` marks the plan through the ticket chokepoint instead of reading a
        sprint board."""
        ticket = task.ticket
        return {"source": SOURCE_TICKETS, "ref": ticket.ref if ticket else task.story_key}

    def _park_review_demotion(self, task: StoryTask, result: SessionResult) -> VerifyOutcome:
        """A review that demoted the ticket to ``awaiting-operator`` (``[operator]
        on_review_demotion = "park"``): there is no sprint board to regress, so
        this is the base gate and latch alone — ``verify_review_tickets`` holds
        the park to its pair and a non-empty action list — and the latched
        actions turn the commit window's plan write into the same ``blocked``
        park a dev park gets (:meth:`_terminal_plan_write`)."""
        return self._gate_review_demotion(task, result)

    def _reset_spec_for_repair(self, task: StoryTask) -> None:
        """Re-open the bound plan before a repair leg: ``mark <ref> in-progress``
        (reason ``repair``, through :meth:`_spec_status_write`), then strip the
        stale terminal section — the base's trusted-file checks and strip, on the
        plan ``find`` named. That plan is known before launch, so a leg whose
        verification failed before the spec was recorded is still re-opened:
        build-auto routes a ``built`` plan to review, not to a resumed build.
        No-op while the plan is absent (a pre-plan HALT)."""
        if not task.spec_file:
            plan = self._bound_plan(task)
            if plan is None or not plan.is_file():
                return
            task.spec_file = str(plan)
        super()._reset_spec_for_repair(task)

    def _post_dev_state_sync(self, task: StoryTask, result_json: dict | None) -> None:
        """No-op: tickets mode has no sprint board to mirror the plan onto, so no
        ``board_advance_intended`` is ever recorded either."""

    def _carry_board_advance(self, task: StoryTask) -> None:
        """No-op: there is no sprint board to carry an advance to, whatever a
        restored task's ``board_advance_intended`` says."""

    # ------------------------------------------------------------- rollback

    def _spec_confine_root(self, task: StoryTask) -> Path:
        """A bound ticket's plan is restored only inside the store root (the
        active workspace's ``output_folder``, where ``tickets.py`` keeps every
        initiative); an unbound task keeps the base root."""
        if task.ticket is None:
            return super()._spec_confine_root(task)
        return self.workspace.paths.output_folder

    def _owned_plan_writer(self) -> OwnedPlanWriter | None:
        return _TicketPlanWriter(self)

    def _route_plan(self, task: StoryTask, target: str) -> None:
        """Re-route a rolled-back plan to ``target`` through ``mark``: reason
        ``rollback`` to ``ready-for-dev``, ``rearm`` to a re-drive's
        ``in-progress``/``in-review``. A plan already there is left alone; any
        other target, an absent or unreadable plan, or a refused mark raises
        :class:`~bmad_loop.recovery_flow.OwnedPlanRefused`."""
        plan = self._bound_plan(task)
        ticket = task.ticket
        if plan is None or ticket is None:
            raise OwnedPlanRefused(f"{task.story_key} has no ticket binding")
        try:
            state = _plan_state(plan)
        except (OSError, UnicodeDecodeError) as e:
            raise OwnedPlanRefused(f"cannot read {plan}: {e}") from e
        if state is None:
            raise OwnedPlanRefused(f"{plan} is absent")
        status, blocked_reason, _ = state
        if status == target and not blocked_reason:
            return
        reason = _ROLLBACK_ROUTE_REASONS.get(target)
        if reason is None:
            raise OwnedPlanRefused(f"no plan-transition reason routes a plan to {target!r}")
        try:
            self._workspace_ticket_tree().mark(
                ticket.ref, target, reason=reason, expected_plan=plan, journal=self.journal
            )
        except TicketsError as e:
            raise OwnedPlanRefused(f"tickets.py {e.kind}: {e}") from e

    def _after_code_rollback(self, task: StoryTask) -> None:
        """Re-arm the bound plan once a rollback returned. The reset keeps the
        artifact folders' untracked files, so a plan the attempt created and
        carried to ``in-progress``, ``in-review`` or ``built`` survives it (a
        tracked plan goes back to its baseline bytes, or its pre-launch snapshot
        through the recovery flow), and would otherwise send the next dispatch to
        resume or review against code that is gone. A plan holding only
        frontmatter is deleted (``discard_unbuilt_plan``), as upstream's
        unattended-builds contract asks; any other is marked ``ready-for-dev``
        (reason ``rollback``). Either way the plan moves only through the ticket
        chokepoint — never by a reset, a stash or a preserve ref of its own.

        Nothing is done for an unbound task, an absent plan, a plan still at or
        before ``ready-for-dev`` (or parked, done, dropped), or a re-drive that
        restores its change (``restore_patch``: the recovery flow routes that
        plan to ``in-review`` itself). A plan that cannot be read or re-armed
        pauses at ``ticket-tree``; a resume rolls back and re-arms again."""
        plan = self._bound_plan(task)
        ticket = task.ticket
        if plan is None or ticket is None or task.restore_patch:
            return
        try:
            state = _plan_state(plan)
        except (OSError, UnicodeDecodeError) as e:
            self._pause_rearm(task, f"cannot read {plan}: {e}")
        if state is None or state[0] not in _REARMED_AFTER_ROLLBACK:
            return
        tree = self._workspace_ticket_tree()
        try:
            if is_frontmatter_only(state[2]):
                tree.discard_unbuilt_plan(ticket.ref, plan, self.journal)
            else:
                tree.mark(
                    ticket.ref,
                    "ready-for-dev",
                    reason="rollback",
                    expected_plan=plan,
                    journal=self.journal,
                )
        except TicketsError as e:
            self._pause_rearm(task, f"tickets.py {e.kind}: {e}")

    def _pause_rearm(self, task: StoryTask, detail: str) -> NoReturn:
        reason = (
            f"re-arming {task.story_key}'s plan after its rollback failed ({detail}) — "
            f"the code is back at the attempt baseline but the plan is not; fix the "
            f"ticket tree, then {self._resume_hint()}"
        )
        gates.notify(self.policy, self.run_dir, f"plan re-arm failed: {task.story_key}", reason)
        raise RunPaused(reason, PAUSE_TICKET_TREE, task.story_key)
