"""The child WORKER run contract for parallel ticket fan-out.

A worker is an ordinary tickets run — its own run id, dir, journal, state,
adapters, signal watcher and mux session — spawned by a COORDINATOR run to build
exactly one ticket unit while the coordinator keeps integrating. A v7 sweep
coordinates the same way: its worker is a sweep run that builds one bundle the
coordinator registered, from the intent document of the coordinator's placeholder
task. The contract:

* **Seeded, never re-derived.** The worker is launched as the hidden
  ``bmad-loop run --worker-of <coordinator-run> --worker-unit <ref>
  --worker-base <sha>`` with ``BMAD_LOOP_SLOT`` / ``BMAD_LOOP_SLOTS`` on its process
  env (`envvars.worker_slot_env`). It copies the coordinator's pins verbatim
  (`WorkerSeed.from_parent`): ``target_branch``, ``initiative``,
  ``initiative_folder``, ``parent_initiative`` and ``store_topology``. A live
  ``active_initiative`` edit or a store reclassification mid-run therefore cannot
  put sibling workers on different trees. The unit ref rides
  ``RunState.story_filter`` (the tickets pick scope) with ``max_stories = 1``; the
  pins land on ``RunState.worker_of`` / ``worker_slot`` / ``worker_slots`` /
  ``worker_base``.
* **Build only.** The unit's worktree opens on the pinned dispatch base, never on
  the target ref, and the worker drives it to ``Phase.BUILT``. It never checks out
  in the main repo, never composes or advances an integration candidate, never
  merges, never enqueues into the integration lane and never assigns a
  ``dispatch_seq``: every landing is the coordinator's. An integration attempt
  inside a worker is an invariant violation and raises `WorkerIntegrationRefused`.
  A worker never commits to or advances the target (no carry commit, no
  landing): a DEFERRED unit's harvested-findings carry, like every ledger
  publication, is its coordinator's, made in the integration lane in dispatch
  order (`Engine._settle_deferred_head`).
* **No run-level work.** No pick loop, epic boundary, run-end retrospective,
  auto-sweep, preserve-ref prune or run-summary notification. Pick-time admission
  (hitl, refine, plan checkpoint, dependencies, a dirty initiative, the ledger
  gates) is the coordinator's: the worker binds its unit directly and runs only
  the tree lookup and the ignored-plan gate.
* **The outcome file.** Whatever happens, the worker's last state save is followed
  by ``<run_dir>/worker-outcome.json`` (`build_worker_outcome`,
  `write_worker_outcome`, atomic and confined to the run dir). The coordinator
  reads that file (`read_worker_outcome`), never the worker's exit code. A worker
  that reaches BUILT records ``finished`` — true from its own view — so a plain
  ``resume`` refuses it, and `runs.worker_held` keeps its BUILT worktree out of
  every automatic or explicit reclaim while its coordinator is unfinished.
* **Stop.** ``bmad-loop stop <worker-run>`` lodges in the worker's own run dir like
  any run's stop; the loop-head check and the adapters' owner probe honor it.

This module is a leaf: it imports only `model`, `platform_util` and the stdlib, so
worktree_flow, engine, runs and cli can all import it without a cycle. No LLM call
anywhere: this is deterministic orchestration.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .model import RunState
from .platform_util import atomic_write_text_confined

WORKER_OUTCOME_FILE = "worker-outcome.json"
WORKER_OUTCOME_SCHEMA_VERSION = 1

_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class WorkerIntegrationRefused(RuntimeError):
    """An integration attempt inside a worker run: an invariant violation.

    Raised from every integration entry point (`WorktreeFlow.merge_local` and the
    candidate compose/advance) when ``RunState.worker_of`` is set. Never caught to
    degrade: a worker reaching one is a bug in the build/land split."""


class WorkerOutcomeError(ValueError):
    """A ``worker-outcome.json`` that exists but cannot be trusted: unreadable,
    undecodable, not a JSON object, or written under another schema version."""


def is_full_sha(value: str) -> bool:
    """True for a full lowercase SHA-1 (40) or SHA-256 (64) object name."""
    return _FULL_SHA.fullmatch(value) is not None


@dataclass(frozen=True)
class WorkerSeed:
    """Everything a worker run is minted from: the coordinator's identity and
    pins, the one unit it builds, its pinned dispatch base and its slot."""

    worker_of: str
    unit: str
    base: str
    slot: int
    slots: int
    target_branch: str
    initiative: str
    initiative_folder: str
    parent_initiative: str | None
    store_topology: dict[str, str | None]
    # A re-cut unit's earlier spend (`StoryTask.spend_carry`), None otherwise.
    carry: dict[str, Any] | None = None
    # The code repositories the coordinator reserved for the unit (workspace mode).
    repos: tuple[str, ...] = ()

    @classmethod
    def from_parent(
        cls, parent: RunState, *, unit: str, base: str, slot: int, slots: int
    ) -> WorkerSeed:
        """Seed a worker from its coordinator's state, copying the pins verbatim.
        A unit the coordinator re-cut (its persisted placeholder counts a
        ``recut_count``) also carries that placeholder's spend, so the worker's
        task starts from every earlier attempt's tokens and worked time. In a
        workspace the placeholder's reserved repositories are pinned too: other
        tickets were admitted on the promise that this one stays inside them."""
        placeholder = parent.tasks.get(unit)
        carry = None
        if placeholder is not None and placeholder.recut_count:
            carry = placeholder.spend_carry()
        return cls(
            worker_of=parent.run_id,
            unit=unit,
            base=base,
            slot=slot,
            slots=slots,
            target_branch=parent.target_branch,
            initiative=parent.initiative,
            initiative_folder=parent.initiative_folder,
            parent_initiative=parent.parent_initiative,
            store_topology=dict(parent.store_topology),
            carry=carry,
            repos=placeholder.reserved_repos if placeholder is not None else (),
        )


def parent_refusal(parent: RunState) -> str | None:
    """Why ``parent`` cannot coordinate a worker, or None when it can: a tickets
    story run, or a v7 sweep (one that recorded its initiative and store
    topology), that is unfinished, not itself a worker or a replay, and holds a
    pinned target branch. A chained initiative child's story run coordinates
    its child's tickets; a chained child's sweep stays sequential
    (``SweepEngine._coordination_unavailable_reason``), so it is refused."""
    if parent.run_type == "sweep":
        # A v7 sweep records its initiative and store topology at launch
        # (`runsetup.compose_sweep`); its bundles are the units a worker builds.
        if not (parent.store_topology and parent.initiative):
            return f"run {parent.run_id}: a v6 sweep cannot coordinate workers"
    elif parent.run_type != "story":
        return f"run {parent.run_id} is a {parent.run_type} run, not a story or sweep run"
    elif parent.source != "tickets":
        return f"run {parent.run_id} builds from {parent.source}; workers build tickets only"
    if parent.finished:
        return f"run {parent.run_id} is finished"
    if parent.worker_of:
        return f"run {parent.run_id} is itself a worker; a worker run cannot coordinate workers"
    if parent.replay_of:
        return f"run {parent.run_id} is a kept-unit replay run; it cannot coordinate workers"
    if parent.run_type == "sweep" and parent.parent_initiative:
        return f"run {parent.run_id} is a chained child run's sweep; it cannot coordinate workers"
    if not parent.target_branch:
        return f"run {parent.run_id} has no pinned target branch"
    return None


def build_worker_outcome(state: RunState) -> dict[str, Any]:
    """The ``worker-outcome.json`` payload for ``state``'s current record."""
    unit = state.story_filter or ""
    task = state.tasks.get(unit)
    pause: dict[str, Any] | None = None
    if state.paused:
        pause = {
            "reason": state.paused_reason,
            "stage": state.paused_stage,
            "story_key": state.paused_story_key,
            "reset_at": state.paused_reset_at,
            "limit_class": state.paused_limit_class,
        }
    return {
        "schema_version": WORKER_OUTCOME_SCHEMA_VERSION,
        "run_id": state.run_id,
        "worker_of": state.worker_of,
        "unit": state.story_filter,
        "slot": state.worker_slot,
        "slots": state.worker_slots,
        "dispatch_base": state.worker_base,
        "phase": task.phase.value if task is not None else None,
        "commit_sha": task.commit_sha if task is not None else None,
        "branch": task.branch if task is not None else None,
        "worktree_path": task.worktree_path if task is not None else None,
        "defer_reason": task.defer_reason if task is not None else None,
        "finished": state.finished,
        "stopped": state.stopped,
        "crashed": state.crashed,
        "crash_error": state.crash_error,
        "pause": pause,
    }


def write_worker_outcome(run_dir: Path, payload: dict[str, Any]) -> None:
    """Publish ``payload`` atomically as ``<run_dir>/worker-outcome.json``.

    Confined to ``run_dir``: a link planted at a parent refuses
    (`platform_util.UnconfinedWriteError`, an OSError) rather than writing through
    it."""
    atomic_write_text_confined(
        run_dir / WORKER_OUTCOME_FILE,
        json.dumps(payload, indent=2, sort_keys=True),
        confine_root=run_dir,
    )


def read_worker_outcome(run_dir: Path) -> dict[str, Any] | None:
    """The worker's published outcome, or None ONLY when the file is absent.

    Raises `WorkerOutcomeError` on a file that exists but cannot be read (any
    other OSError — a directory at the path, a permission fault — or bytes that
    are not UTF-8), undecodable JSON, a non-object document or a
    ``schema_version`` other than `WORKER_OUTCOME_SCHEMA_VERSION`: a fault never
    reads as "no outcome yet", and the coordinator faults that one worker on it
    and goes on with its siblings."""
    path = run_dir / WORKER_OUTCOME_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise WorkerOutcomeError(
            f"{path}: unreadable worker outcome ({type(e).__name__}: {e})"
        ) from e
    try:
        payload: object = json.loads(text)
    except ValueError as e:
        raise WorkerOutcomeError(f"{path}: undecodable worker outcome: {e}") from e
    if not isinstance(payload, dict):
        raise WorkerOutcomeError(f"{path}: worker outcome is not a JSON object")
    doc: dict[str, Any] = {
        str(k): v for k, v in payload.items()
    }  # pyright: ignore[reportUnknownVariableType]
    version = doc.get("schema_version")
    if isinstance(version, bool) or version != WORKER_OUTCOME_SCHEMA_VERSION:
        raise WorkerOutcomeError(
            f"{path}: worker outcome schema_version {version!r}, "
            f"expected {WORKER_OUTCOME_SCHEMA_VERSION}"
        )
    return doc
