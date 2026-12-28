"""Interactive escalation resolution.

When a run pauses on a CRITICAL escalation the agent that raised it is already
gone (its tmux window was killed on completion), so there is nothing to talk
to. This module instead launches a *fresh* interactive agent — the
`bmad-loop-resolve` skill — attached to the caller's terminal, seeded with the
escalation detail and the frozen spec. The human and the agent disambiguate the
spec; the agent writes a `resolution.json` marker. The caller (cli.cmd_resolve)
then re-arms the story (runs.rearm_escalation) and resumes the run.

The orchestrator never parses the conversation: the durable output is the
edited frozen spec on disk plus the resolution marker.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Iterable
from pathlib import Path
from stat import S_ISREG
from typing import Any

from . import devcontract, frontmatter, worksource
from .adapters.base import SessionSpec
from .engine import _session_task_id
from .escalation import critical_escalations
from .journal import TASK_CYCLE_ARTIFACTS, Journal
from .model import PAUSE_ESCALATION, RunState, StoryTask
from .platform_util import safe_segment
from .runs import (
    journal_entries_or_none,
    live_stories_root,
    rebase_recorded_project_path,
    redrive_base_ref,
    spec_reaches_the_redrive,
    task_spec_path,
    validate_restore_latch,
)
from .tickets_source import EPIC_CLOSED, path_overlaps

RESOLVE_DIR = "resolve"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant: {value}")


def _parse_finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON float: {value}")
    return parsed


def _story_dir(run_dir: Path, story_key: str) -> Path:
    return run_dir / RESOLVE_DIR / safe_segment(story_key)


def context_path(run_dir: Path, story_key: str) -> Path:
    return _story_dir(run_dir, story_key) / "context.json"


def _context_stories_root(task: StoryTask | None, state: RunState, project_root: Path) -> Path:
    """Resolve the stories tree against the live project after a project move.

    A delegation, not a second implementation. `context.json` and the TUI's escalation
    modal are the two READ sides of one gesture whose WRITE side is `rearm_escalation`,
    so they have to agree on the tree by construction: this module answered the moved
    mount while `tui.app` answered the main checkout, which is the same
    one-surface-two-trees split the anchor exists to close, merely relocated to a
    different pair of surfaces. Kept as a named wrapper because the call site is
    stories-mode-only (sprint mode must not probe for a stories root at all)."""
    return live_stories_root(task, state, project_root)


def resolution_path(run_dir: Path, story_key: str) -> Path:
    return _story_dir(run_dir, story_key) / "resolution.json"


class ResolutionError(Exception):
    """resolution.json exists but cannot be used (unreadable / not a JSON object)."""


def read_resolution(run_dir: Path, story_key: str) -> dict[str, Any] | None:
    """Parse the resolve agent's ``resolution.json`` marker. Returns None ONLY
    when the marker is absent; a present-but-unusable marker (unreadable, bad
    JSON, non-object top level) raises ResolutionError instead. The file is the
    agent's recorded decision — possibly including a ``restore_patch`` (the
    intent-gap patch-restore path, BMAD-METHOD #2564) — and a re-arm consumes
    the escalation, so collapsing corruption into "nothing recorded" would
    silently downgrade a confirmed restore to an unrecoverable from-scratch
    re-drive. The caller validates the ``restore_patch`` path itself before
    acting on it."""
    path = resolution_path(run_dir, story_key)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        # UnicodeDecodeError is a ValueError, not an OSError — a non-UTF-8 marker
        # must raise the clean ResolutionError, not crash (same class as the
        # read_frontmatter / stories read-path hardening).
        raise ResolutionError(f"resolution marker {path} is unreadable ({e})") from e
    if not isinstance(doc, dict):
        raise ResolutionError(f"resolution marker {path} is not a JSON object")
    return doc


def _gather_escalations(
    run_dir: Path,
    state: RunState,
    story_key: str,
    *,
    start: int = 0,
    skipped: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The CRITICAL escalations recorded by this story's sessions, newest first,
    each DISTINCT escalation exactly once, paired with how many DISTINCT entries
    were withheld as already answered.

    ``start`` is ``task.escalations_resolved_upto`` — a position in the append-only
    ``task.sessions`` list, stamped by ``runs.rearm_escalation`` when a resolve cycle
    recorded a resolution (DW-11). Records BELOW it were already put to the human and
    answered, so their escalations are not shown again; the count of those the human
    can no longer see is returned for the operator, never written into
    ``context.json`` (the agent-facing contract is the unanswered set alone). The
    default 0 reproduces the pre-DW-11 walk byte-for-byte, which is what a
    pre-upgrade ``state.json`` deserializes to.

    Reads each session's tasks/<task_id>/ artifacts — the same files the engine
    inspected when it decided to pause. WHICH files is not spelled here: it is
    ``journal.TASK_CYCLE_ARTIFACTS``, the one list this reader shares with the two
    adapters that clear the same directory in ``start_session``, so a name added
    there reaches all three sites at once. Ordering is `reversed(task.sessions)`
    and, within a directory, that constant's own order — result.json before
    escalation.json; a duplicate keeps its FIRST occurrence's position, which is
    what preserves "newest first". Four guards, each for a defect this reader
    hit on the way to the operator:

    * ``seen_ids`` — ``task.sessions`` is append-only and a re-arm deliberately
      does NOT clear it, so state can carry two records under one ``task_id``.
      ``sweep._rearm_generation`` bumps the id namespace for new restarts but
      does not migrate records already persisted, and both records address the
      SAME mutable ``tasks/<id>/escalation.json`` — reading it per record
      attributes the abandoned cycle's escalation to the fresh session too.
      Open each directory once.
    * the content-keyed map — the sweep skill's own contract
      (``skills/bmad-loop-sweep/automation-mode.md``) tells a producer to
      write ``escalation.json`` and then mirror the same entries into
      ``result.json`` ``escalations``. That mirroring is deliberate and stays;
      the READER absorbs it, so a compliant producer is not shown to the human
      twice. The key is canonical JSON because the two copies are parsed
      separately — identity cannot see the mirroring and ``dict`` is unhashable
      — and ``setdefault`` makes the first occurrence win. De-duplication is
      global across the pass, not per directory; it removes only exact repeats,
      so a directory holding CRITICAL A in one file and A + B in the other still
      yields both.
    * the ``except`` tuple and shared list guard — ``build_context`` is an
      OBSERVATION path: a malformed artifact must cost its own contents and
      nothing more, never raise out to the interactive resolve command.
      ``UnicodeDecodeError`` is a ``ValueError``, not an ``OSError`` (the same
      rationale recorded on ``read_resolution`` above), and ``json.loads`` can
      also raise a plain ``ValueError`` when an integer exceeds Python's configured
      digit limit. Deeply nested input can raise ``RecursionError`` while either
      parsing the document or canonicalizing an entry, so both operations live
      under the same artifact-level guard. ``critical_escalations`` owns the
      list-only shape guard shared by every control-loop caller, so malformed
      ``escalations`` values contribute nothing here just as they do elsewhere.
      This reader re-checks the shape only AFTER that selector has run, and not
      to avoid a crash: the recheck decides whether the artifact counts as READ,
      so a wrong-shaped one reaches ``skipped`` instead of passing for an empty
      one — see that parameter's note below.
    * the ``stat`` classification and its ``S_ISREG`` check — deciding ABSENT from
      UNREADABLE cannot go through ``Path.is_file()``, whose error behavior splits by
      interpreter. Through 3.13 it re-raises anything outside
      ``pathlib._IGNORED_ERRNOS`` (ENOENT, ENOTDIR, EBADF, ELOOP), so an artifact under
      an EACCES directory raised straight out of this observation path and out of
      ``cmd_resolve`` — the one thing the bullet above promises never happens. On 3.14
      the body became ``os.path.isfile``, which swallows every error and calls that
      same artifact ABSENT, so nothing reached ``skipped`` and the caller stamped
      coverage over escalations it never read. ``stat`` answers with an errno instead:
      ENOENT and ENOTDIR are genuine absence and stay a bare ``continue`` — the
      dominant case, since a task dir normally holds only one of these names, and
      counting it as a skip would withhold coverage from every resolve cycle,
      permanently. Everything else — EACCES, EIO, ESTALE, EBADF, and now ELOOP — is an
      artifact that EXISTS and cannot be read, so it joins ``skipped`` under the same
      shown-side condition. ELOOP changing sides is deliberate, and it is the one
      reading this switch changes on EVERY interpreter rather than just one: a symlink
      cycle answered False through 3.13 because ELOOP(40) is IN the ignored tuple, and
      on 3.14 because ``os.path.isfile`` swallows it too. It is a degrade either way,
      and this module withholds coverage rather than laundering one into a durable
      claim. ``Path.stat`` is what makes a single ``except OSError`` enough here:
      MEASURED as ``OSError`` errno 40 on 3.11, 3.13 and 3.14 alike, unlike
      ``Path.resolve``, which raises ``RuntimeError`` on a loop under 3.11 and nothing
      at all under 3.13. ``S_ISREG`` survives the switch because ``is_file()`` answered
      False for a directory or a FIFO at that path while ``stat`` succeeds on both —
      without it a directory would reach ``read_text`` as an ``IsADirectoryError``, and
      a FIFO would BLOCK there forever, wedging the interactive command this reader
      serves.

    The watermark is a FIFTH concern layered onto that same single walk, not a
    second pass: ``reversed(task.sessions)`` reaches the unanswered tail first, so
    entries are routed into two content-keyed maps by the record's own index and the
    suppressed count is the answered keys that never appeared in the shown map. Two
    consequences are deliberate. An entry raised on BOTH sides of the watermark is
    shown and counted 0 — "not shown" is the claim the number makes, so it must never
    count something the operator can see. And ``start`` only SELECTS a map; nothing is
    indexed with it, so a watermark past the end of the list yields an empty shown
    list rather than an IndexError. A ``task_id`` repeated across the watermark is
    opened once by ``seen_ids``, at its newest occurrence — the shown side, the
    conservative direction.

    ``skipped`` is an OUT-parameter, and it exists because the degrade above is
    silent in exactly the place silence is unaffordable. An artifact dropped by the
    ``except`` costs its own escalations — but ``runs.rearm_escalation`` then stamps
    ``escalations_resolved_upto = len(task.sessions)``, which covers the session that
    artifact belonged to. A transient read fault (a network mount, a truncated write
    still in flight) therefore buries every escalation in it FOREVER: the next cycle
    reads the file fine and withholds it as already answered. The caller refuses to
    record coverage when this set is non-empty, which is the same
    observe-and-degrade contract this reader already keeps — it just stops the
    degrade from being laundered into a durable claim.

    It is an out-parameter rather than a third return value on purpose: the
    ``(list, int)`` pair is asserted by ~20 tests and read positionally by
    ``build_context``, and this signal has one consumer. Only skips on the SHOWN
    side are recorded — ``target is found`` — because those are the records the
    watermark would NEWLY cover. A skip below ``start`` was already covered by the
    previous cycle's watermark, so re-covering it buries nothing; it costs only the
    withheld COUNT, which claims nothing durable. Paths are collected rather than a
    bare tally so a duplicate artifact cannot inflate the answer."""
    task = state.tasks.get(story_key)
    if task is None:
        return [], 0
    seen_ids: set[str] = set()
    found: dict[str, dict[str, Any]] = {}
    answered: dict[str, dict[str, Any]] = {}
    last = len(task.sessions) - 1
    for offset, session in enumerate(reversed(task.sessions)):
        if session.task_id in seen_ids:
            continue
        seen_ids.add(session.task_id)
        target = found if last - offset >= start else answered
        task_dir = run_dir / "tasks" / session.task_id
        for fname in TASK_CYCLE_ARTIFACTS:
            fpath = task_dir / fname
            try:
                st = fpath.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                if skipped is not None and target is found:
                    skipped.add(str(fpath))
                continue
            if not S_ISREG(st.st_mode):
                continue
            try:
                doc = json.loads(
                    fpath.read_text(encoding="utf-8"),
                    parse_constant=_reject_json_constant,
                    parse_float=_parse_finite_json_float,
                )
                if not isinstance(doc, dict):
                    raise ValueError("artifact is not a JSON object")
                if "escalations" not in doc:
                    # The ordinary shape of a clean ``result.json``: nothing was
                    # raised, so there is nothing to show and nothing hidden. NOT a
                    # skip — counting it as one would withhold coverage from every
                    # resolve cycle, permanently.
                    continue
                artifact_entries: dict[str, dict[str, Any]] = {}
                for esc in critical_escalations(doc):
                    artifact_entries.setdefault(json.dumps(esc, sort_keys=True), esc)
                if not isinstance(doc["escalations"], list):
                    # Deliberately AFTER the selector, and no longer a crash guard:
                    # ``escalation._escalation_list`` absorbs a non-list at the shared
                    # predicate, which is the single definition of what CONTRIBUTES and
                    # must run for this artifact too, so this reader keeps no private
                    # shape guard that could drift from the engine and sweep callers.
                    # What the predicate cannot answer is whether the artifact was
                    # READ, and that is this walk's own question: an ``escalations`` key
                    # holding the wrong shape is, from here, indistinguishable from a
                    # file truncated mid-write. Raise so it reaches ``skipped`` by the
                    # same ``except`` the other read faults use, and the watermark
                    # cannot launder it into durable coverage. Nothing is discarded —
                    # the selector already answered a non-list with no entries.
                    raise ValueError("'escalations' is not a list")
            except (OSError, ValueError, RecursionError):
                if skipped is not None and target is found:
                    skipped.add(str(fpath))
                continue
            for key, esc in artifact_entries.items():
                target.setdefault(key, esc)
    return list(found.values()), sum(1 for key in answered if key not in found)


def escalation_reason(state: RunState, run_dir: Path, story_key: str) -> str | None:
    """The reason ``story_key`` escalated, for the resolve context's ``paused_reason``.

    The run's ``paused_reason`` answers only while the run is paused at the escalation
    stage on THIS story. A resume clears the pause before its engine starts, so a run
    left with the story still escalated has none (#958), and resolving ``--story B``
    while paused on A must not hand B's session A's reason. Otherwise the reason is
    the last ``story-escalated`` journal row for the story; None when the journal is
    unreadable or holds no such row, which the skill reports as a malformed context."""
    if state.paused_stage == PAUSE_ESCALATION and state.paused_story_key == story_key:
        return state.paused_reason
    entries = journal_entries_or_none(run_dir)
    if entries is None:
        return None
    for entry in reversed(entries):
        if entry.get("kind") == "story-escalated" and entry.get("story_key") == story_key:
            reason = entry.get("reason")
            return reason if isinstance(reason, str) else None
    return None


def build_context(
    state: RunState,
    run_dir: Path,
    story_key: str,
    *,
    isolation: str,
    project_root: Path | None = None,
    code_root: Path | None = None,
) -> tuple[Path, int, int]:
    """Write resolve/<story_key>/context.json for the resolve skill to read, and
    return it beside the number of already-answered escalations withheld from it and
    the number of session artifacts this walk could NOT read.

    The withheld count is for the OPERATOR's terminal (`cli.cmd_resolve` prints it) and
    is deliberately not a `context.json` field: the skill's contract is singular —
    resolve the escalation you are shown — and a count of things the agent cannot see is
    not something it can act on. It comes from the same single walk that produced the
    shown list, never from a second `_gather_escalations` call subtracting lengths.

    The unreadable count rides the SAME walk for the same reason, and it is a third
    return value rather than a second out-parameter because it has to cross a process's
    worth of control flow: `cli.cmd_resolve` is the only surface that can advance
    `escalations_resolved_upto` (the TUI hard-codes `resolution_recorded=False`), and a
    non-zero count there means this cycle showed the human strictly less than the
    watermark would claim they answered. The caller withholds coverage on it — see
    `_gather_escalations`' `skipped` for why the alternative is permanent burial. Zero
    on every ordinary run, so the coverage path is unchanged whenever the run-dir reads
    cleanly.

    `isolation` is the LIVE policy's `scm.isolation`, and it is required rather than
    defaulted for the reason this surface exists at all: three of the fields below —
    `restore_supported`, `spec_reaches_the_redrive`, `redrive_base_ref` — are claims
    about a re-drive that has NOT happened yet, and run state cannot answer them. The
    mode is re-read at every resume and a mid-run change is journalled, never refused,
    so the recorded `task.worktree_path` says only how the escalated attempt RAN. A
    defaulted mode would hand the agent an in-place answer for a run that mounts (or the
    reverse) with nothing to signal it — the defect being fixed, re-introduced at the
    seam that reports it."""
    task = state.tasks.get(story_key)
    isolated_redrive = isolation == "worktree"
    current_project_root = project_root if project_root is not None else Path(state.project)
    current_code_root = code_root if code_root is not None else state.code_root
    context_spec_path = (
        rebase_recorded_project_path(task_spec_path(task, state), state, current_project_root)
        if task and task.spec_file
        else None
    )
    # Patch-restore availability (#2564): the shared `validate_restore_latch`
    # verdict, not a local copy of one leg. Any of them — worktree isolation (the
    # re-drive discards and re-mounts the unit's worktree), a spec-less escalation,
    # a pre-planning sentinel wedge — means the orchestrator would reject a
    # `restore_patch` after the session; told to the agent up front so it never
    # negotiates a restore it can't honor.
    restore_supported = task is not None and (
        validate_restore_latch(state, task, story_key, worktree_isolation=isolated_redrive) is None
    )
    traits = worksource.resumed_traits_for(state.source)
    stories_ctx: dict[str, Any] | None = None
    if traits.has_spec_folder:
        # Which tree holds this run's STORY MANIFEST — the workspace root, answered by
        # `runs.live_stories_root` rather than by `task_spec_root`. Sprint mode consumes
        # no stories data, so it must not probe for a stories root at all.
        stories_root = _context_stories_root(task, state, current_project_root)
        stories_ctx = _stories_context(
            state, story_key, stories_root, task, context_spec_path=context_spec_path
        )
    # The persisted detection verdict is authoritative, matching re-arm. A real spec
    # may legally have a sentinel-shaped basename, while a recorded sentinel remains a
    # sentinel even when its file is unreadable or has disappeared.
    sentinel = traits.sentinels and task is not None and bool(task.sentinel_kind)
    # DW-11: hide what an earlier resolve cycle already answered. `start` is the task's
    # own watermark — 0 for a task never resolved, and for every pre-upgrade
    # `state.json`, which is the unfiltered pre-DW-11 walk.
    unreadable: set[str] = set()
    escalations, withheld = _gather_escalations(
        run_dir,
        state,
        story_key,
        start=task.escalations_resolved_upto if task else 0,
        skipped=unreadable,
    )
    context = {
        "story_key": story_key,
        "run_id": state.run_id,
        # The interactive session deliberately stays rooted at the BMAD project, while
        # code and git may live in the run's separately configured repository root.
        # Serialize the caller's live snapshot without another canonicalization step:
        # these are stable POSIX-form context strings, not a new path-resolution seam.
        "project_root": rebase_recorded_project_path(
            state.bmad_root, state, current_project_root
        ).as_posix(),
        "code_root": current_code_root.as_posix(),
        # Absolute, matching the shape `bmad-loop-resolve/SKILL.md` documents: an
        # isolated unit's `spec_file` is persisted RELATIVE to the mount project
        # (`model.StoryTask._serialized_worktree_path`) and the agent session runs
        # from the project root, where the main checkout carries the same
        # implementation-artifacts-relative path — the raw value would name the wrong
        # tree's copy. `task_spec_path` provides the persisted anchor; when the whole
        # project moved, `rebase_recorded_project_path` carries that project-owned
        # spelling onto the live session root without resolving it through the OS.
        # as_posix() for the same reason `resolution_path` below uses it — the
        # context contract is one string on every OS — and because the value this
        # replaces was ALREADY posix under isolation: `_serialized_worktree_path`
        # persists the relative form with `.as_posix()`. It also normalizes the
        # NON-isolated absolute case, which was previously emitted verbatim: on Windows
        # that changes `C:\\...\\spec.md` to `C:/.../spec.md`. Deliberate — one
        # spelling for every reader — and consumed by an agent, which accepts '/'.
        "spec_file": context_spec_path.as_posix() if context_spec_path is not None else None,
        "baseline_commit": task.baseline_commit if task else None,
        "paused_reason": escalation_reason(state, run_dir, story_key),
        # Where the escalation's environment fault was detected (DW-523), a closed
        # `model.ENV_FAULT_SITES` slug; None when the escalation is not one. Set,
        # it tells the session the spec needs no change: the environment does.
        "env_fault_site": task.env_fault_site if task else None,
        "escalations": escalations,
        # as_posix so the context contract is the same string on every OS (the
        # path is consumed by the agent, and Python/tools accept '/' on Windows).
        "resolution_path": resolution_path(run_dir, story_key).as_posix(),
        "restore_supported": restore_supported,
        # Whether an edit to `spec_file` survives to the re-drive that reads it. Under
        # isolation the mount is discarded by `engine._finish_inflight`, so the agent
        # can otherwise spend a whole session editing a file with no future and see
        # every write succeed. `rearm_escalation` already journals
        # `rearm-spec-write-unreachable` on this same verdict; naming it here is what
        # lets the session act on it instead of learning it afterwards.
        # Guarded on `task.spec_file` as `spec_file` above is, and additionally on the
        # stories sentinel the context just discovered: a verdict about whether a
        # frozen-spec edit SURVIVES is meaningless when the file is absent, and a
        # sentinel flow explicitly edits upstream intent rather than its sentinel.
        "spec_reaches_the_redrive": (
            spec_reaches_the_redrive(task, state, isolated_redrive=isolated_redrive)
            if task and task.spec_file and not sentinel
            else None
        ),
        # WHERE a correction has to land to be read. Emitted beside the verdict
        # because on its own `spec_reaches_the_redrive: false` states a problem with
        # no remedy: the session is told the edit is doomed, and the obvious repair
        # (commit it) is wrong in two different ways for an isolated unit. Committing
        # from the main checkout cannot include a file that lives in the linked unit
        # worktree, and committing on the unit's own branch does not put it on the ref
        # the replacement worktree is cut from. That ref is this one — the run's
        # PINNED `target_branch` when the re-drive will MOUNT, `HEAD` otherwise, and
        # for a parallel WORKER's mounting re-drive the commit its coordinator pinned
        # at dispatch (`task.dispatch_base`), which no commit can move — and it is the
        # ref `rearm_escalation`'s readiness proof reads, so the session and the
        # orchestrator quote one answer.
        #
        # Keyed on the LIVE isolation mode, not on the recorded mount. This file is
        # written by a SEPARATE process, before the resume runs, so it is the one
        # consumer no amount of resume-time bookkeeping on `task.worktree_path` could
        # reach: reading the mount here sent the session to commit on the pinned branch
        # for a run whose policy had since flipped to `none`, where the re-drive reads
        # `HEAD` in the main checkout and never looks — and answered `HEAD` for the
        # mirror flip, where it mounts and never reads a working tree at all.
        "redrive_base_ref": (
            redrive_base_ref(state, isolated_redrive=isolated_redrive, task=task) if task else None
        ),
        # The coordinator run that dispatched this run as a parallel WORKER, else
        # None. Beside a non-`HEAD` `redrive_base_ref` it says that ref is a pinned
        # dispatch commit no commit reaches; while `spec_reaches_the_redrive` is also
        # false, the session names the worker's two exits (resume from that base as it
        # stands, or abandon the worker) instead of sending the human to commit on any
        # branch. A spec shared with the re-drive keeps the ordinary resolution.
        "worker_of": state.worker_of or None,
    }
    # Workspace mode: `code_root` is then the BMAD repository itself, so name the code
    # repositories the item targets: the checkout its attempt edited, and the operator's
    # own one, on the branch a re-drive is cut from.
    if task and task.code_repos:
        context["code_repos"] = {
            name: {
                **{
                    field: rebase_recorded_project_path(
                        Path(record[key]), state, current_project_root
                    ).as_posix()
                    for field, key in (("checkout", "active"), ("repository", "repo"))
                },
                "target": record["target"],
            }
            for name, record in task.code_repos.items()
        }
    # Stories mode: hand the resolver the manifest intent (the story entry) and a
    # sentinel indicator, so it sees WHAT the story is meant to do and WHETHER the
    # frozen spec even exists yet (a sentinel has no plan to edit — resolve the
    # underlying ambiguity instead). Sprint mode leaves the context unchanged.
    if stories_ctx:
        context["stories"] = stories_ctx
    # tickets mode: the ticket the escalation is about, and its plan as it reads now —
    # the status and blocked reason build-auto's HALT left, and its result excerpt.
    if traits.name == worksource.SOURCE_TICKETS:
        ticket_plan = context_spec_path
        if ticket_plan is None and task is not None and task.ticket is not None:
            # the binding records the plan absolute under the launch-time project
            ticket_plan = rebase_recorded_project_path(
                Path(task.ticket.plan), state, current_project_root
            )
        context["tickets"] = _tickets_context(
            state, run_dir, story_key, task, plan_path=ticket_plan
        )
    path = context_path(run_dir, story_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(context, indent=2, allow_nan=False), encoding="utf-8")
    return path, withheld, len(unreadable)


def _stories_context(
    state: RunState,
    story_key: str,
    root: Path,
    task: StoryTask | None,
    *,
    context_spec_path: Path | None,
) -> dict[str, Any]:
    """The stories-mode extension of the resolve context: the spec folder, the
    manifest entry for the story (title/description/checkpoint flags/invoke_dev_with),
    and — when the task persisted a pre-planning-halt sentinel verdict — a sentinel
    indicator using that recorded kind/path plus the best-effort blocking condition.
    An unreadable manifest or sentinel never changes the recorded mode."""
    from . import stories

    # `root`, not `Path(state.project)`: the caller resolved it with
    # `_context_stories_root`, so this block reads the manifest and sentinel out of the
    # tree the RUN owns. One `context.json` that names two trees is worse than one that names
    # the wrong one — `sentinel.path` and `blocking_condition` would otherwise describe a
    # file the re-arm will never touch, or vanish entirely because the main checkout has
    # no sentinel while the mount does.
    folder = stories.resolve_spec_folder(root, state.spec_folder)
    ctx: dict[str, Any] = {"spec_folder": state.spec_folder}
    try:
        entry = stories.load_stories(folder).get(story_key)
    except (stories.StoriesError, OSError, UnicodeDecodeError):
        entry = None
    if entry is not None:
        ctx["story"] = {
            "id": entry.id,
            "title": entry.title,
            "description": entry.description,
            "spec_checkpoint": entry.spec_checkpoint,
            "done_checkpoint": entry.done_checkpoint,
            "invoke_dev_with": entry.invoke_dev_with,
        }
    if task is not None and task.sentinel_kind:
        sentinel_kind = task.sentinel_kind
        sentinel_path = context_spec_path
        try:
            condition = (
                stories.recorded_blocking_condition(sentinel_path.read_text(encoding="utf-8"))
                if sentinel_path is not None
                else ""
            )
        except (OSError, UnicodeDecodeError):
            condition = ""
        ctx["sentinel"] = {
            "kind": sentinel_kind,
            "path": sentinel_path.as_posix() if sentinel_path is not None else None,
            "blocking_condition": condition,
        }
    return ctx


# How much of a ticket plan's `## Auto Run Result` the resolve context carries.
TICKET_RESULT_EXCERPT_CHARS = 2000


def _tickets_context(
    state: RunState,
    run_dir: Path,
    story_key: str,
    task: StoryTask | None,
    *,
    plan_path: Path | None,
) -> dict[str, Any]:
    """The tickets-mode extension of the resolve context: the ticket binding the run
    persisted (``ref``, ``ticket_id``, ``title``, ``epic``), the plan path, and what
    the plan reads now — ``plan_status``, ``blocked_reason`` and an excerpt of its
    ``## Auto Run Result`` (``auto_run_result``). Read natively, never through
    ``tickets.py``. A plan that is absent reads as nulls; one that cannot be read
    reads as nulls too, and so do the frontmatter fields of a plan whose
    frontmatter is missing, unparseable or not a mapping. Either fault is
    journaled as ``resolve-ticket-context-unreadable`` — through a journal pinned
    to ``state`` — so the null is never mistaken for an empty plan."""
    ticket = task.ticket if task is not None else None
    plan = plan_path if plan_path is not None else Path(ticket.plan) if ticket else None
    ctx: dict[str, Any] = {
        "ref": ticket.ref if ticket else None,
        "ticket_id": ticket.id if ticket else None,
        "title": ticket.title if ticket else None,
        "epic": ticket.epic_slug if ticket else None,
        "plan": plan.as_posix() if plan is not None else None,
        "plan_status": None,
        "blocked_reason": None,
        "auto_run_result": None,
    }
    if plan is None or not plan.exists():
        return ctx
    try:
        text = plan.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        Journal(run_dir, pin=state).append(
            "resolve-ticket-context-unreadable",
            story_key=story_key,
            plan=str(plan),
            error=f"{e.__class__.__name__}: {e}",
        )
        return ctx
    result = devcontract.parse_auto_run_result(text)
    ctx["auto_run_result"] = result.detail[:TICKET_RESULT_EXCERPT_CHARS] if result.present else None
    fault = frontmatter.frontmatter_fault(text)
    if fault is not None:
        Journal(run_dir, pin=state).append(
            "resolve-ticket-context-unreadable", story_key=story_key, plan=str(plan), error=fault
        )
        return ctx
    fm = frontmatter.parse_frontmatter(text)
    reason = fm.get("blocked_reason")
    ctx["plan_status"] = frontmatter.status_of(fm) or None
    ctx["blocked_reason"] = str(reason) if reason not in (None, "") else None
    return ctx


EPIC_CLOSE_SKILL = "bmad-agent-po"


def epic_close_prompt(
    *,
    slug: str,
    initiative: str,
    initiative_folder: Path,
    epic_file: Path,
    retrospective: Path,
    verdict: str | None,
    parent: str | None,
    rejected: bool,
    versioning: str,
    repo: Path | None,
) -> str:
    """The one-line canonical first prompt of an epic-close session: bmad-agent-po's
    closure check for epic ``slug``, with the absolute paths it works on, the
    recorded retrospective ``verdict``, the parent clause of a chained run, the
    rejected clause, and where the closed epic file is committed — ``repo`` is the
    code repo for ``code-repo`` and the store repo for ``store-repo``, unused for
    ``none``. Pure: it reads no file. Raises ValueError on an unknown
    ``versioning``, or on a versioned store with no ``repo``."""
    if versioning == "none":
        commit = "; the store is unversioned, so there is nothing to commit"
        clean = ""
    elif versioning in ("code-repo", "store-repo") and repo is not None:
        where = "the repo" if versioning == "code-repo" else "the store repo"
        commit = f", then commit the epic file in {where} at {repo.as_posix()}"
        clean = " and its epic folder has no uncommitted change"
    else:
        raise ValueError(f"no epic-close commit hint for versioning {versioning!r} (repo {repo})")
    parts = [
        f"/{EPIC_CLOSE_SKILL} Run your epic closure check for epic {slug} of initiative "
        f"{initiative}.",
        f"Initiative folder: {initiative_folder.as_posix()}.",
        f"Epic file: {epic_file.as_posix()}.",
        f"Retrospective: {retrospective.as_posix()} "
        f"(verdict: {verdict if verdict else 'none recorded by this run'}).",
    ]
    if parent:
        parts.append(
            f"{initiative} is a child of parent {parent}, which [core] active_initiative "
            f"names; work in the child folder above."
        )
    if rejected:
        parts.append("The run stays held until this epic is closed.")
    parts.append(f"If ready, set its status to done (or dropped){commit}.")
    parts.append(f"bmad-loop resumes only when the epic file reads done or dropped{clean}.")
    return " ".join(parts)


def epic_close_missing(
    epic_status: str, dirty_paths: Iterable[str], epic_prefix: str, versioning: str
) -> list[str]:
    """What an epic-close session left undone, deterministically: the epic's
    status when it is not ``done``/``dropped``, and the dirty repo-relative paths
    in or containing ``epic_prefix`` (the epic folder, the
    ``tickets_source.path_overlaps`` rule). Dirt outside the epic folder is not
    the session's to answer, and ``versioning == "none"`` checks no dirt at all.
    An empty list means verified."""
    missing: list[str] = []
    if epic_status not in EPIC_CLOSED:
        missing.append(f"the epic reads {epic_status or 'no status'}")
    if versioning == "none":
        return missing
    touched = sorted(
        {path.rstrip("/") for path in dirty_paths if path_overlaps(path.rstrip("/"), epic_prefix)}
    )
    if touched:
        shown = ", ".join(touched[:5]) + (
            f" and {len(touched) - 5} more" if len(touched) > 5 else ""
        )
        missing.append(f"{epic_prefix}: uncommitted {shown}")
    return missing


def run_session(
    adapter,
    project: Path,
    run_dir: Path,
    story_key: str,
    *,
    generation: int,
    model: str = "",
    effort: str = "",
) -> bool:
    """Launch the interactive resolve agent attached to the caller's terminal.

    Blocks until the agent session exits. Returns whether the agent produced a
    resolution marker. The context file must already be written (build_context).

    Nothing consumes this session's ``task_id``: no task dir is created,
    ``interactive_argv`` ignores it, ``interactive_env`` does not export it, and no
    ``SessionRecord`` is appended. It is minted through ``engine._session_task_id``
    anyway because this was the FOURTH hand-mint site outside that chokepoint and
    there are now none. The property being restored is whole-composition
    sanitization: sanitizing ``story_key`` alone and concatenating the suffix AFTER
    can push a key already at ``MAX_SEGMENT`` back past it, and ``safe_segment``'s
    digest differs between the two orders. Since nothing reads the id, no collision
    follows from one — ``seq`` is a hardcoded 1 and several ``cmd_resolve`` paths
    return before the re-arm, so a later resolve of the same story may legitimately
    re-mint a byte-identical id.

    ``generation`` is required with no default for the reason that docstring gives —
    an implicit 0 is right in every run that never re-armed and wrong only on the one
    that did, so a default here would reproduce the defect at this seam. ``cmd_resolve``
    CALLS this before ``runs.rearm_escalation``, so the value it passes is the one still
    on disk, i.e. pre-bump. Not because the read is ordered against the bump: the re-arm
    reloads state and mutates its own copy, leaving the caller's ``task`` untouched.
    """
    spec = SessionSpec(
        task_id=_session_task_id(story_key, "resolve", 1, generation),
        role="dev",
        prompt=f"/bmad-loop-resolve {story_key}",
        cwd=project,
        env={
            # deliberately NOT BMAD_LOOP_MODE: this session is interactive, a
            # human is present, the skill must be allowed to ask.
            "BMAD_LOOP_RUN_DIR": str(run_dir),
            "BMAD_LOOP_STORY_KEY": story_key,
            "BMAD_LOOP_RESOLVE_CONTEXT": str(context_path(run_dir, story_key)),
        },
        model=model,
        effort=effort,
    )
    # Drop any marker from a previous resolve of this story: otherwise the agent
    # sees it and reports "already resolved", and a session that records nothing
    # would still look like it produced a resolution.
    marker = resolution_path(run_dir, story_key)
    marker.unlink(missing_ok=True)
    argv = adapter.interactive_argv(spec)
    env = {**os.environ, **adapter.interactive_env(spec)}
    subprocess.run(argv, cwd=str(project), env=env)  # attached, inherited stdio
    return marker.is_file()


def run_epic_close_session(
    adapter,
    project: Path,
    run_dir: Path,
    slug: str,
    prompt: str,
    *,
    model: str = "",
    effort: str = "",
    skill_dir: str | None = None,
) -> int:
    """Launch the interactive epic-close agent for epic ``slug`` attached to the
    caller's terminal, with ``prompt`` (:func:`epic_close_prompt`) as its first
    prompt. ``skill_dir`` is the located skill's ``{skill_dir}`` spelling
    (:func:`skill_locate.prompt_skill_dir`), None for the primary tree.

    Blocks until the session exits. The session ends on process exit, as the
    resolve agent's does, never on prose. The returncode is returned for the
    journal only and is never trusted: the caller verifies the epic folder from
    the tree afterwards (:func:`epic_close_missing`), so no marker file is
    written or read. A ``NotImplementedError`` from ``interactive_argv`` (an
    adapter with no interactive mode) propagates to the caller, as with
    :func:`run_session`.
    """
    spec = SessionSpec(
        task_id=_session_task_id(slug, "epic-close", 1, 0),
        role="dev",
        prompt=prompt,
        cwd=project,
        env={
            # deliberately NOT BMAD_LOOP_MODE: this session is interactive, a
            # human is present, the skill must be allowed to ask.
            "BMAD_LOOP_RUN_DIR": str(run_dir),
            "BMAD_LOOP_EPIC_REF": slug,
        },
        model=model,
        effort=effort,
        skill_dir=skill_dir,
    )
    argv = adapter.interactive_argv(spec)
    env = {**os.environ, **adapter.interactive_env(spec)}
    return subprocess.run(argv, cwd=str(project), env=env).returncode  # attached, inherited stdio
