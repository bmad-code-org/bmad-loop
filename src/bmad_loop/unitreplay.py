"""Standalone kept-unit replay for a FINISHED run (DW-525).

`bmad-loop resolve <finished-run> --reverify --story <key>`. Under
``scm.isolation = "worktree"`` + ``scm.keep_failed`` a DEFERRED unit's worktree and
branch outlive the run, so the kept work is re-verifiable — but a finished run has no
resume for `resolve --reverify` to ride (DW-522 re-arms a PAUSED run). The contract:

* A NEW **replay run** is minted — fresh run id, dir, journal and state — seeded with
  ONE copy of the finished run's task, latched for a verify replay by the same
  `runs.latch_for_reverify` the paused re-arm uses, with ``RunState.replay_of`` naming
  the finished run (pinned at mint, never re-derived on resume). It is then resumed
  through the ordinary resume path, whose `Engine._finish_inflight` reverify arm
  reopens the unit, replays verify, reviews per policy and integrates.
  `Engine._loop` returns right after that recovery for a replay run: it never picks
  another story, runs the run-end retrospective or auto-sweeps.
* The replay run BORROWS the kept worktree in place, held by a mount lease. git
  refuses to `git worktree move` a tree with a populated submodule, so the tree stays
  in the run dir that physically holds it — the LENDER, found from the mount path,
  never from ``replay_of``: a replay of a replay borrows the origin's tree, and a
  replay minted by an older binary (which moved the tree under its own
  ``worktrees/``) lends that. The lease is the marker file
  ``<lender>/mount-leases/<replay-run-id>`` (`runs.write_mount_lease`), and
  `runs.lease_held` keeps the lender from every reclaim (`reconcile_stale_worktrees`
  at `run`/`sweep` start, `clean`, `delete`/`archive`) while the replay run is
  unfinished. Release is implicit: the replay run finishes (it lands, or `--abandon`
  closes it) or its dir is gone. The replay run's teardown is confined to the
  lender's ``worktrees/`` through the lease (`WorktreeFlow.mount_confinement_root`,
  `_leased_mount_root`).
* The double-replay guard is the lease scan under the lender's state lock
  (`_refuse_leased_rival`: a lease for the same unit from the same source whose
  replay run dir exists refuses, and so does one from another source — a chained
  replay of the same tree — while its replay run still needs it) plus the journal
  hand-off (`runs.standalone_replay_refusal` refuses a
  unit already handed to a published replay run).
* The finished run is never re-opened: its ``state.json`` is read, never written (it
  stays ``finished``; a lease is a marker file, not state), and its journal gets
  exactly one ``unit-replay-handoff`` pointer naming the replay run. The replay
  run's journal opens with ``unit-replay-start``.
* The mint is a transaction. Under the FINISHED run's state lock: the locked
  re-check (state re-loaded, the refusal re-run, liveness, ``generation``
  unchanged). Under the LENDER's state lock — the same lock when the finished run
  lends its own tree; for a chained replay the finished run's lock is released
  first, as locks never nest: the lease scan, the run dir claim, the lease, then a
  re-proof that the mount still stands (there, not a link, registered, the recorded
  inode). Every lease-gated removal reads the lease under that lock too, so none
  can interleave with the lease write (`_lease_mount`). The replay run's own publication
  follows outside the lock, because `journal.state_lock` refuses to nest two runs'
  locks (and `save_state` / `runs.delete_run` take the replay run's). Any failure
  removes the claimed run dir, then unlinks the lease this mint wrote once that dir
  is gone (a run dir the unwind refused keeps its lease); the worktree is never
  touched, and nothing persisted in the finished run changes.

Refused, each with its own message (`runs.standalone_replay_refusal`): an in-place
(non-worktree) task, a detached `scm.branch_per = "run"` unit, sweep runs,
stories-mode runs, and a story already done on the main checkout's sprint board, or
a board that cannot be read (DW-533). The mint-time board read does not cover a replay
run resumed later (`--no-resume`, or paused and resumed after another run finished the
story), so `WorktreeFlow.refuse_superseded_replay` re-reads the main checkout's board
right before the replay run's merge starts: a done row or an unreadable board journals
``replay-merge-refused`` and keeps the branch and escalates, leaving the replay run paused
(DW-534). No LLM call anywhere: this is deterministic orchestration.

Closing a replay run whose unit escalated (DW-535): `bmad-loop resolve <replay-run>
--abandon`. Plain ``resume`` re-pauses at the escalation, ``--adopt-branch`` meets the
same board gate again and a re-arm re-drives a superseded story, so the operator
vouches the work is superseded and `abandon_replay_run` closes the run instead. Scoped
to a replay run paused at an escalation whose named task is ESCALATED
(`abandon_refusal` holds the replay-run, phase and kept-work checks; the pause check
stays with each caller). Under the replay run's state lock it parks any
uncommitted state of the kept worktree (or a detached HEAD's commits the unit branch
lacks) on a ``refs/attempt-preserve-dirty/*-abandon`` ref
(`workspace.preserve_abandoned_unit`) and journals it as ``replay-abandon-snapshot``,
discards the integration candidate a failed compose preserved under the run's
``candidates/`` (the ``replay-abandoned`` row's ``candidate_worktree``) and the run's
parked candidate under ``candidate-pool/``, and refuses
while any other worktree is registered under the run dir (DW-659), then
removes the worktree with
`workspace.discard_worktree` passing no branch — the kept branch always survives;
for a leased mount its rmtree fallback is confined to the lender's ``worktrees/`` —
verifies the worktree is gone from disk and from git's list, and that no worktree
under the lender still holds the unit (a tree moved there by hand; a repair write:
a leftover raises and the run stays paused), journals ``replay-abandoned``, then saves
the run ``finished`` with its pause cleared, which releases its mount lease. The
task stays ESCALATED with its ``branch`` and ``worktree_path`` as the record. A
worktree already gone (an earlier abandon crashed after the teardown) skips straight
to the state write, reporting the snapshot ref that attempt journaled. The sprint
board, the deferred-work ledger, the finished origin run (beyond the release of the
lease it holds) and the run's mux session are never touched; no engine runs.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import runs, runsetup, verify, worksource
from .bmadconfig import ProjectPaths
from .journal import Journal, load_state, save_state, state_lock
from .model import Phase, RunState, StoryTask
from .platform_util import (
    comparable_path,
    is_link_like,
    pinned_root_identity,
    root_identity_record,
)
from .policy import Policy
from .workspace import (
    WORKTREE_DIRNAME,
    candidate_pool_path,
    candidate_worktree_path,
    discard_candidate_pool,
    discard_candidate_worktree,
    discard_worktree,
    preserve_abandoned_unit,
    unit_worktrees_dir,
)


class ReplayError(Exception):
    """The replay run could not be minted. The kept worktree was never moved, the
    claimed run dir is removed, and the mount lease this mint wrote is unlinked once
    it is (a lease whose unlink failed names an absent run dir, which releases it)."""


def mint_replay_run(
    *,
    project: Path,
    paths: ProjectPaths,
    policy: Policy,
    finished_run_dir: Path,
    story_key: str,
    expected_generation: int,
    trusted_config_digest: str,
    force: bool = False,
) -> Path:
    """Mint the replay run for ``story_key``'s kept unit of the finished run at
    ``finished_run_dir`` and return the new run dir — persisted, resumable (neither
    paused nor finished), not yet driven. No engine is constructed here.

    ``expected_generation`` is the task generation the caller's lock-free checks
    saw; a different one under the lock refuses (the story changed meanwhile).
    ``force`` admits an ``unknown`` engine liveness, as `resolve --force` does; a
    provably-live engine always refuses. Raises ReplayError."""
    lent = _Lent()
    try:
        with state_lock(finished_run_dir):
            finished = load_state(finished_run_dir)
            task = finished.tasks.get(story_key)
            if task is None:
                raise ReplayError(f"run {finished.run_id} has no task for story {story_key}")
            if task.generation != expected_generation:
                raise ReplayError(
                    f"story {story_key} changed while resolve was in progress — not replaying"
                )
            refusal = runs.standalone_replay_refusal(
                finished, task, story_key, run_dir=finished_run_dir, project_root=project
            )
            if refusal is not None:
                raise ReplayError(refusal)
            live = runs.engine_liveness(finished_run_dir)
            if live == "alive":
                raise ReplayError(f"run {finished.run_id} is still live — stop it first")
            if live == "unknown" and not force:
                raise ReplayError(
                    f"run {finished.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to replay. Confirm the engine process is gone, then re-run "
                    "with --force (`stop` cannot verify or clear an unverifiable pid)."
                )
            # The finished run's records are launch-time and never re-stamped: after a
            # project move the worktree and the code root follow the live project
            # (`standalone_replay_refusal` located them there). The
            # recorded mount stays the base the task's own absolute spellings re-home
            # from — they were written while the run ran at the old path.
            recorded_src = Path(task.worktree_path)
            src = runs.rebase_recorded_project_path(recorded_src, finished, project)
            code_root = runs.rebase_recorded_code_root(finished, project)
            lender = _physical_lender(src, project)
            chained = comparable_path(lender) != comparable_path(finished_run_dir)
            if not chained:
                _lease_mount(
                    lent, project, lender, finished.run_id, story_key, code_root, src, task
                )
        if chained:
            # A replay of a replay borrows the origin's tree, so the lender is
            # another run. Every lease-gated removal (`runs.delete_run`,
            # `runs.archive_run`, the reclaim, `clean`) reads the lease under the
            # LENDER's state lock, so the lease is written and the mount re-proved
            # under that lock. `state_lock` never nests two runs: the finished
            # run's lock is released first, and a rival mint that passes its checks
            # meanwhile meets this one's lease under the lender's lock and refuses.
            with state_lock(lender):
                _lease_mount(
                    lent, project, lender, finished.run_id, story_key, code_root, src, task
                )
        assert lent.new_dir is not None and lent.run_id is not None and lent.claim is not None
        new_dir, run_id = lent.new_dir, lent.run_id
        state = _replay_state(
            finished,
            task,
            story_key,
            run_id=run_id,
            project=project,
            paths=paths,
            policy=policy,
            src=recorded_src,
            mount=src,
            trusted_config_digest=trusted_config_digest,
            run_dir_identity=runsetup._claim_identity(lent.claim),
        )
        _publish_replay_run(new_dir, state, story_key, src=src, project=project)
        _journal_handoff(finished_run_dir, finished, story_key, replay_run=run_id, src=src, dst=src)
    except BaseException:
        if lent.claim is not None and lent.new_dir is not None:
            runsetup._unwind_composition(project, lent.new_dir, None, lent.claim)
        if lent.lease is not None and not _present(lent.new_dir):
            # Only once the borrower dir is gone: the unwind refuses to remove a run
            # another process has started driving, and the lease still holds the
            # lender's tree for that run. A lease whose borrower dir is absent
            # releases (`runs.lease_held`) and no longer blocks a later mint
            # (`_refuse_leased_rival`), so a failed unlink leaves it inert.
            with contextlib.suppress(OSError):
                lent.lease.unlink()
        raise
    return new_dir


def _present(path: Path | None) -> bool:
    """Whether ``path`` may still exist: False only when it is None or its
    ``lstat`` says it is absent. A probe fault reads as present (fail closed)."""
    if path is None:
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


@dataclass
class _Lent:
    """What `_lease_mount` has taken so far, for `mint_replay_run`'s unwind."""

    run_id: str | None = None
    new_dir: Path | None = None
    claim: os.stat_result | None = None
    lease: Path | None = None


def _lease_mount(
    lent: _Lent,
    project: Path,
    lender: Path,
    replay_of: str,
    story_key: str,
    code_root: Path,
    src: Path,
    task: StoryTask,
) -> None:
    """Claim the replay run dir, lease the kept worktree at ``src`` from ``lender``
    to it, and re-prove the mount, recording each step on ``lent``. The caller
    holds ``lender``'s state lock: a lease-gated removal reads the lease under it.

    Claim → lease → re-prove: a removal that reads this lease finds its borrower
    dir present with no state yet, and holds. One that ran before the lease was
    written left the mount gone, which the re-proof refuses."""
    _refuse_leased_rival(lender, replay_of, story_key)
    run_id = runs.new_run_id()
    new_dir = project / runs.RUNS_DIR / run_id
    try:
        lent.claim = runsetup._claim_run_dir(new_dir)
    except SystemExit as e:  # an id collision: the claim refuses, never adopts
        raise ReplayError(f"replay run id {run_id} already exists — retry") from e
    lent.run_id, lent.new_dir = run_id, new_dir
    try:
        lent.lease = runs.write_mount_lease(
            lender,
            replay_run=run_id,
            replay_of=replay_of,
            story_key=story_key,
            worktree=str(src),
        )
    except (OSError, ValueError) as e:
        raise ReplayError(
            f"cannot lease the kept worktree of story {story_key} from run "
            f"{lender.name} to the replay run ({type(e).__name__}: {e})"
        ) from e
    _reprove_mount(code_root, src, task, story_key)


def _physical_lender(src: Path, project: Path) -> Path:
    """The run dir that physically holds the kept worktree mounted at ``src``: the
    run whose ``worktrees/`` dir ``src`` sits directly in, under this project's runs
    dir. Derived from the mount path, never from ``replay_of``: a replay of a replay
    borrows the origin's tree, so the origin is the run to hold, and a replay minted
    by an older binary (which moved the tree under its own ``worktrees/``) lends it
    itself. Raises ReplayError for any other placement."""
    lender = src.parent.parent
    runs_dir = project / runs.RUNS_DIR
    if (
        src.parent.name != WORKTREE_DIRNAME
        or not runs.is_valid_run_id(lender.name)
        or comparable_path(lender.parent) != comparable_path(runs_dir)
    ):
        raise ReplayError(
            f"the kept worktree {src} is not directly under a run's worktrees directory "
            f"in {runs_dir}, so no run can lend it to a replay; recover the work by hand "
            "from its branch"
        )
    return lender


def _refuse_leased_rival(lender: Path, replay_of: str, story_key: str) -> None:
    """Raise ReplayError while ``lender`` lends ``story_key``'s kept unit of run
    ``replay_of`` to a replay run that may still exist. Read under the finished
    run's state lock, so two mints of one unit cannot both pass: the journal
    hand-off scan (`runs.standalone_replay_refusal`) sees only a PUBLISHED replay.

    A lease blocks while its borrower dir exists or its existence cannot be probed;
    an absent borrower (an unwound or deleted mint) does not block. An unreadable
    lease cannot be ruled out as a rival, so it blocks too unless its borrower is
    absent, and an unlistable ``mount-leases/`` refuses (fail closed).

    A lease of the same unit from ANOTHER source is the same physical tree too (a
    lender holds one kept tree per story): a chained replay borrowed it through a
    replay of this run. That one blocks while its borrower still needs the tree
    (`runs.lease_held`'s rules: unfinished, stateless or unreadable), so a chained
    replay is still admitted once the replay it chains from has finished, and a
    replay of the origin cannot share the tree with a live chained replay even when
    the hand-off journal that would name it is gone or unreadable."""
    try:
        leases = runs.read_mount_leases(lender)
    except OSError as e:
        raise ReplayError(
            f"cannot list the mount leases of run {lender.name} to rule out a rival "
            f"replay of story {story_key} ({type(e).__name__}: {e}); not replaying"
        ) from e
    for lease in leases:
        if lease.readable and lease.story_key != story_key:
            continue
        if (
            lease.readable
            and lease.replay_of != replay_of
            and not runs.lease_holds(lender, lease.replay_run)
        ):
            continue
        borrower = lender.parent / lease.replay_run
        if runs.is_valid_run_id(lease.replay_run):
            try:
                borrower.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                pass
        where = lender / runs.MOUNT_LEASES_DIR / lease.replay_run
        if not lease.readable:
            raise ReplayError(
                f"the mount lease {where} cannot be read, so it may name a rival replay "
                f"of story {story_key}; not replaying — inspect it, and remove it if "
                "the replay run it names is gone"
            )
        note = (
            runs.stateless_borrower_note(borrower) if runs.is_valid_run_id(lease.replay_run) else ""
        )
        raise ReplayError(
            f"story {story_key}'s kept unit was already handed to replay run "
            f"{lease.replay_run}" + (note or f"; see `bmad-loop status {lease.replay_run}`")
        )


def _reprove_mount(code_root: Path, src: Path, task: StoryTask, story_key: str) -> None:
    """Raise ReplayError unless ``src`` still holds the kept unit after its lease was
    written: there, not a link, registered as a worktree of ``code_root``, and the
    inode the finished run recorded for it (when it recorded one; ``st_dev`` is not
    compared, it can renumber across a reboot). Runs under the lender's state lock,
    which every lease-gated removal takes too, so no removal can interleave with it;
    one that finished before the lease was written (or a hand removal) is caught here."""
    where = f"the kept worktree of story {story_key} at {src}"
    if not os.path.lexists(src):
        raise ReplayError(f"{where} is gone; recover the work by hand from its branch")
    if src.is_symlink():
        raise ReplayError(f"{where} is a symlink, not the kept worktree")
    try:
        registered = verify.worktree_is_registered(code_root, src)
    except verify.GitError as e:
        raise ReplayError(f"{where}: its git registration cannot be read ({e})") from e
    if not registered:
        raise ReplayError(f"{where} is not a registered worktree of {code_root}")
    if task.worktree_identity is None:
        return
    try:
        ino = os.lstat(src).st_ino
    except OSError as e:
        raise ReplayError(f"{where} cannot be read ({e})") from e
    if ino != task.worktree_identity[1]:
        raise ReplayError(
            f"{where} no longer holds the directory the finished run kept there (another inode)"
        )


def _replay_state(
    finished: RunState,
    task: StoryTask,
    story_key: str,
    *,
    run_id: str,
    project: Path,
    paths: ProjectPaths,
    policy: Policy,
    src: Path,
    mount: Path,
    trusted_config_digest: str,
    run_dir_identity: tuple[int, int] | None,
) -> RunState:
    """The replay run's launch state: one copy of ``task`` re-homed from ``src`` onto
    ``mount`` and latched for a verify replay, scoped to that story alone."""
    # A copy through the persisted form (JSON round-trip included), so nothing is
    # shared with the finished run's objects; spec paths come out relative to the
    # OLD mount project.
    seeded = StoryTask.from_dict(json.loads(json.dumps(task.to_dict(finished.mount_project(task)))))
    # Absolute spellings into the old mount must follow the move: the replay's
    # artifact gate reads the latest completed dev result's `spec_file`, which a
    # session reports as an absolute path in the tree it ran in.
    seeded.spec_file = rehomed(seeded.spec_file, src, mount)
    seeded.dispatched_spec_file = rehomed(seeded.dispatched_spec_file, src, mount)
    seeded.restore_patch = rehomed(seeded.restore_patch, src, mount)
    for record in seeded.sessions:
        if record.result_json is not None and isinstance(record.result_json.get("spec_file"), str):
            record.result_json["spec_file"] = rehomed(record.result_json["spec_file"], src, mount)
    state = runsetup.build_run_state(
        run_id=run_id,
        project=project,
        repo_root=paths.repo_root,
        policy=policy,
        epic_filter=None,
        story_filter=story_key,
        max_stories=1,
        source=worksource.SOURCE_SPRINT,
        spec_folder="",
        trusted_config_digest=trusted_config_digest,
        run_dir_identity=run_dir_identity,
    )
    state.run_type = "story"
    state.replay_of = finished.run_id
    state.target_branch = finished.target_branch
    seeded.worktree_path = str(mount)
    # Re-recorded from the live mount the mint just re-proved, rather than trusting
    # the finished run's record (DW-446).
    seeded.worktree_identity = root_identity_record(mount)
    state.tasks = {story_key: seeded}
    seeded.rebase_spec_paths_on(state.mount_project(seeded) or mount)
    runs.latch_for_reverify(seeded, "deferred")
    return state


def rehomed(raw: str | None, src: Path, dst: Path) -> str | None:
    """``raw`` moved from under ``src`` to the same place under ``dst``; anything
    else (empty, relative, outside ``src``) unchanged."""
    if not raw or not Path(raw).is_absolute():
        return raw
    try:
        rel = Path(raw).relative_to(src)
    except ValueError:
        # Spelled through a symlinked prefix (macOS /var -> /private/var): compare
        # the resolved spellings before giving up.
        try:
            rel = Path(raw).resolve().relative_to(src.resolve())
        except (OSError, RuntimeError, ValueError):
            return raw
    return str(dst / rel)


def _publish_replay_run(
    run_dir: Path, state: RunState, story_key: str, *, src: Path, project: Path
) -> None:
    """Open the replay run's journal with `unit-replay-start`, then persist its state
    and the out-of-tree config pin (#498), as `runsetup.compose_run` does."""
    task = state.tasks[story_key]
    journal = Journal(run_dir, pin=state)
    journal.append(
        "unit-replay-start",
        replay_of=state.replay_of,
        story_key=story_key,
        branch=task.branch,
        from_worktree=str(src),
        worktree=task.worktree_path,
        baseline=task.baseline_commit or "",
    )
    save_state(run_dir, state)
    runs.write_trusted_config_digest(project, state.run_id, state.trusted_config_digest)


def _journal_handoff(
    finished_run_dir: Path,
    finished: RunState,
    story_key: str,
    *,
    replay_run: str,
    src: Path,
    dst: Path,
) -> None:
    """The one entry the finished run gets: a pointer to the replay run that now owns
    its kept unit, pinned to the finished run's own recorded identity. Its state.json
    is never written."""
    journal = Journal(finished_run_dir, pin=finished)
    journal.append(
        "unit-replay-handoff",
        story_key=story_key,
        replay_run=replay_run,
        from_worktree=str(src),
        worktree=str(dst),
    )


# ------------------------------------------------- resolve --abandon (DW-535)


class AbandonError(Exception):
    """The replay run could not be abandoned. Raised before any write leaves state,
    journal, worktree and branch untouched; raised after the snapshot or the teardown
    leaves the run paused, with nothing journaled beyond the snapshot's
    ``replay-abandon-snapshot`` row."""


@dataclass(frozen=True)
class AbandonOutcome:
    """What `abandon_replay_run` kept: the unit branch (and whether it still exists
    after the teardown) and the snapshot ref of uncommitted state (or of a detached
    HEAD's commits), if any."""

    branch: str
    branch_kept: bool
    ref: str | None
    # A retry recovered ``ref`` from the journal but it no longer exists: pruned
    # under ``scm.preserve_keep`` between the attempts, its work unrecoverable.
    ref_pruned: bool = False


def abandon_refusal(state: RunState, task: StoryTask, story_key: str) -> str | None:
    """Why `resolve --abandon` cannot close this run for ``story_key``, or None when it
    can (DW-535).

    Shared by `cli._resolve_abandon`'s early exit and `abandon_replay_run`'s locked
    re-check, so the two cannot drift. The pause check stays with each caller, which
    words it for its surface (as `runs.adopt_refusal` does)."""
    if not state.replay_of:
        return (
            f"--abandon closes replay runs only, and run {state.run_id} is not one; "
            f"re-arm the escalation with `bmad-loop resolve {state.run_id}`, or finish "
            f"it from its kept branch with `bmad-loop resolve {state.run_id} "
            "--adopt-branch`"
        )
    if task.phase != Phase.ESCALATED:
        return f"story {story_key} is not escalated (phase: {task.phase})"
    if not task.worktree_path or not task.branch:
        return f"story {story_key} has no kept worktree unit to abandon"
    return None


def abandon_replay_run(run_dir: Path, story_key: str, *, paths: ProjectPaths) -> AbandonOutcome:
    """Close the escalated replay run at ``run_dir`` without merging its unit, under
    the run's state lock (reentrant, so a caller already holding it may call this).

    Order: re-check → registered and owned (`_foreign_worktree_refusal`) →
    snapshot → journal the snapshot → discard the run's own integration candidate
    (`_discard_own_candidate`) and its parked one (`_discard_parked_candidate`) → no
    other worktree under the run dir
    (`_refuse_worktrees_left_under_run`) → teardown → verify gone, with none
    holding the unit under its lender → journal → save state. The snapshot row is written BEFORE the teardown so the ref
    is durably on record while the worktree that held the work still stands. A crash
    or fault after the teardown leaves a paused run with no worktree; re-running
    abandon completes it, reporting the newest snapshot row's ref (after a crash
    between the journal and the save, with a second ``replay-abandoned`` row). ``paths`` is the current config: ``paths.repo_root`` is the
    repository the worktree is registered with (as `WorktreeFlow.reopen_unit` reads
    it). Liveness and the task generation are the CLI caller's locked checks.
    Admission is `runs.escalation_resolvable`, so a replay run a resume left
    unpaused with its unit still escalated (#958) is closable too.
    Raises AbandonError."""
    with state_lock(run_dir):
        state = load_state(run_dir)
        if not runs.escalation_resolvable(state):
            raise AbandonError(runs.not_escalation_pause_message(run_dir.name, state.paused_stage))
        task = state.tasks.get(story_key)
        if task is None:
            raise AbandonError(f"run {run_dir.name} has no task for story {story_key}")
        if (refusal := abandon_refusal(state, task, story_key)) is not None:
            raise AbandonError(refusal)
        if not runs.escalation_story_admitted(state, story_key):
            raise AbandonError(runs.not_escalation_pause_message(run_dir.name, state.paused_stage))
        repo_root = paths.repo_root
        # The recorded mount is launch-time: after a project move, the bare path names
        # a tree that is gone and would send a standing worktree down the
        # already-gone arm — finished unsnapshotted, its contents left to `delete`.
        wt = runs.rebase_recorded_project_path(Path(task.worktree_path), state, paths.project)
        ref: str | None = None
        ref_pruned = False
        if os.path.lexists(wt):
            try:
                registered = verify.worktree_is_registered(repo_root, wt)
            except verify.GitError as e:
                raise AbandonError(
                    f"cannot tell whether {wt} is a registered worktree ({e}); not abandoning"
                ) from e
            if not registered:
                # Not git's linked worktree: git run inside it would address the
                # project checkout, so nothing in it can be snapshotted — and the
                # teardown's rmtree fallback would delete it unsaved.
                raise AbandonError(
                    f"the kept worktree path {wt} exists but is not a registered git "
                    f"worktree of {repo_root}, so its contents cannot be preserved; "
                    "inspect it, remove it by hand, then re-run abandon"
                )
            if (foreign := _foreign_worktree_refusal(run_dir, wt, task)) is not None:
                raise AbandonError(foreign)
            try:
                ref = preserve_abandoned_unit(
                    repo_root, wt, state.run_id, story_key, paths, task.spec_file, task.branch
                )
            except verify.GitError as e:
                raise AbandonError(f"{e}; nothing was abandoned") from e
            if ref is not None:
                Journal(run_dir, pin=state).append(
                    "replay-abandon-snapshot",
                    story_key=story_key,
                    worktree=str(wt),
                    ref=ref,
                )
        # After the unit's own refusals and snapshot, before its teardown: the run's
        # preserved candidate is disposable scaffolding (DW-659), and any other tree
        # left under the run dir refuses here rather than after a partial teardown.
        candidate = _discard_own_candidate(repo_root, run_dir, story_key, task, wt)
        # The run's parked candidate only ever held a landed compose (DW-660).
        _discard_parked_candidate(repo_root, run_dir, task, wt)
        _refuse_worktrees_left_under_run(repo_root, run_dir, wt)
        try:
            if os.path.lexists(wt):
                # A leased mount lives in its lender: the rmtree fallback is confined
                # to the lender's worktrees dir, which `_foreign_worktree_refusal`
                # admitted; a legacy moved mount stays under this run's own.
                discard_worktree(
                    repo_root,
                    str(wt),
                    "",
                    run_dir=run_dir,
                    root=_leased_mount_root(run_dir, wt),
                    on_teardown_degraded=lambda msg: Journal(run_dir, pin=state).append(
                        "worktree-teardown-degraded", story_key=story_key, error=msg
                    ),
                )
            else:
                # Gone already (a crashed earlier abandon, or removed by hand): drop
                # any stale admin entry so the listing below can answer, and recover
                # the snapshot an earlier attempt parked before failing after its
                # teardown — else the journal and stdout read as a clean abandon.
                verify.worktree_prune(repo_root)
                ref = _earlier_abandon_ref(run_dir, story_key)
                # Journaled is not kept: another run's retention may have pruned it
                # since, and reporting it as parked would point at nothing.
                ref_pruned = ref is not None and not verify.ref_exists_checked(repo_root, ref)
            _verify_worktree_gone(repo_root, wt)
            _refuse_unit_left_in_lender(repo_root, run_dir, wt, task)
            # Checked, not `branch_exists`: an unreadable answer must not be journaled
            # as `branch_kept: false` and printed as a deleted recovery branch.
            branch_kept = verify.branch_exists_checked(repo_root, task.branch)
        except verify.GitError as e:
            raise AbandonError(
                f"tearing down the kept worktree {wt} failed ({e}); the run is still "
                "paused — re-run abandon"
            ) from e
        Journal(run_dir, pin=state).append(
            "replay-abandoned",
            story_key=story_key,
            replay_of=state.replay_of,
            branch=task.branch,
            branch_kept=branch_kept,
            worktree=str(wt),
            ref=ref,
            ref_pruned=ref_pruned,
            candidate_worktree=candidate,
        )
        state.clear_pause()
        state.finished = True
        save_state(run_dir, state)
        return AbandonOutcome(
            branch=task.branch, branch_kept=branch_kept, ref=ref, ref_pruned=ref_pruned
        )


def _foreign_worktree_refusal(run_dir: Path, wt: Path, task: StoryTask) -> str | None:
    """Why the standing tree at ``wt`` may not be this task's unit worktree, or None.

    `verify.worktree_is_registered` proves only that ``wt`` is SOME linked worktree
    of the repository, and the teardown removes whatever it is. So ``wt`` must sit
    directly in a worktrees dir this replay run may tear down: the lender's, when
    a sibling run holds this run's mount lease (`_leased_mount_root`; the replay
    mint replays in place), or this run's own (a replay minted by an older binary,
    which moved the tree there). And it must be the directory recorded at its mint
    (``task.worktree_identity``, DW-446). The identity compare is inode-only, as the
    locked `runs.reconcile_root_identities` re-bind is, so a reboot that renumbered
    ``st_dev`` does not refuse. A ``None`` record (an unpinnable or zero-inode mount)
    leaves nothing to compare; the placement check stands alone."""
    own = comparable_path(wt.parent) == comparable_path(unit_worktrees_dir(run_dir))
    if not own and _leased_mount_root(run_dir, wt) is None:
        return (
            f"the kept worktree path {wt} is neither under run {run_dir.name}'s worktrees "
            "directory nor in a run that lends it to this run, so it may not be this "
            "run's unit; inspect it, remove it by hand if it is, then re-run abandon"
        )
    if task.worktree_identity is None:
        return None
    info = pinned_root_identity(wt)
    if info is None or info.st_ino != task.worktree_identity[1]:
        return (
            f"the kept worktree path {wt} no longer holds the directory this run "
            "minted there (a link, or a different tree — possibly another worktree); "
            "inspect it, remove it by hand if it is disposable, then re-run abandon"
        )
    return None


def _leased_mount_root(run_dir: Path, wt: Path) -> Path | None:
    """The worktrees dir holding ``wt`` when a sibling run lends it to the replay
    run at ``run_dir``: ``wt`` sits directly in ``<lender>/worktrees/``, the lender
    is another run dir beside ``run_dir`` with a valid run id, and it holds the
    lease file ``mount-leases/<run_dir.name>`` (`runs.write_mount_lease`).
    Otherwise None. An unreadable lease dir reads as no lease, which refuses. So
    does a lender or ``worktrees/`` dir that is a symlink or a Windows junction, as
    in `WorktreeFlow.mount_confinement_root`: the rmtree confinement resolves its
    root, so a linked root would confine the fallback to wherever the link points."""
    lender = wt.parent.parent
    if (
        wt.parent.name != WORKTREE_DIRNAME
        or lender.name == run_dir.name
        or not runs.is_valid_run_id(lender.name)
        or comparable_path(lender.parent) != comparable_path(run_dir.parent)
        or is_link_like(lender)
        or is_link_like(wt.parent)
    ):
        return None
    return wt.parent if (lender / runs.MOUNT_LEASES_DIR / run_dir.name).is_file() else None


def _earlier_abandon_ref(run_dir: Path, story_key: str) -> str | None:
    """The ref of the newest ``replay-abandon-snapshot`` row an earlier abandon of
    ``story_key`` journaled before its teardown, or None when no attempt parked
    anything. Read from the journal rather than matched against ref names, so a
    serialized ``-r<n>`` snapshot is found and a ref pruned since is still named —
    the caller checks it still exists and reports ``ref_pruned`` when it does not.
    Raises AbandonError when the journal cannot be read — that is not "nothing was
    parked"."""
    try:
        entries = Journal(run_dir).entries()
    except (OSError, UnicodeDecodeError) as e:
        raise AbandonError(
            f"cannot read the journal of run {run_dir.name} to recover the snapshot an "
            f"earlier abandon parked ({e}); the run is still paused — re-run abandon"
        ) from e
    for entry in reversed(entries):
        if (
            isinstance(entry, dict)
            and entry.get("kind") == "replay-abandon-snapshot"
            and entry.get("story_key") == story_key
            and isinstance(entry.get("ref"), str)
        ):
            return entry["ref"]
    return None


def _verify_worktree_gone(repo_root: Path, wt: Path) -> None:
    """Raise AbandonError unless ``wt`` is off disk AND off ``repo_root``'s worktree
    list. A repair write's check: `discard_worktree` is best effort (its rmtree
    fallback and prune swallow failures), so the run is not recorded finished over a
    worktree that survived it."""
    if os.path.lexists(wt):
        raise AbandonError(
            f"the kept worktree {wt} is still on disk after its removal; the run is "
            "still paused — remove it by hand, then re-run abandon"
        )
    try:
        listed = verify.worktree_list(repo_root)
    except verify.GitError as e:
        raise AbandonError(
            f"cannot list the worktrees of {repo_root} to confirm {wt} was removed ({e}); "
            "the run is still paused — re-run abandon"
        ) from e
    target = comparable_path(wt)
    if any(comparable_path(p) == target for p in listed):
        raise AbandonError(
            f"the kept worktree {wt} is still registered with git after its removal; "
            f"the run is still paused — if it is locked, `git worktree unlock {wt}` "
            "first; then `git worktree prune` and re-run abandon"
        )


def _refuse_unit_left_in_lender(repo_root: Path, run_dir: Path, wt: Path, task: StoryTask) -> None:
    """Raise AbandonError while this unit's tree is still registered somewhere under
    the run that lends it: the guard for an in-place replay's tree moved by hand
    within its lender. The recorded path is then absent and reads as already gone,
    but finishing the replay run releases the lease, and the lender's next reclaim
    (`clean`, a `run`/`sweep` start, `delete`) would destroy the moved tree
    unsnapshotted.

    Only this unit's tree is matched, as the lender keeps other units' trees: the
    worktree with ``task.branch`` checked out, or one whose root holds the inode the
    mint recorded (``task.worktree_identity``; a move within the lender is a rename,
    which keeps it, and a finished lender never creates a tree that could reuse it).
    A no-op for a mount no lender leases to this run (`_leased_mount_root`) — a
    legacy moved replay is `_refuse_worktrees_left_under_run`'s — and once the tree
    is removed, so a retry after an earlier abandon's teardown still completes."""
    root = _leased_mount_root(run_dir, wt)
    if root is None:
        return
    lender = comparable_path(root.parent)
    inside = lender.rstrip(os.sep) + os.sep
    try:
        checked_out = verify.branch_checkout_path(repo_root, task.branch)
        listed = verify.worktree_list(repo_root)
    except verify.GitError as e:
        raise AbandonError(
            f"cannot list the worktrees of {repo_root} to confirm this unit is not "
            f"left under run {root.parent.name} ({e}); the run is still paused — re-run "
            "abandon"
        ) from e
    left: list[str] = []
    for path in [*([checked_out] if checked_out is not None else []), *listed]:
        if not comparable_path(path).startswith(inside) or str(path) in left:
            continue
        if path == checked_out:
            left.append(str(path))
            continue
        if task.worktree_identity is None:
            continue
        info = pinned_root_identity(path)
        if info is not None and info.st_ino == task.worktree_identity[1]:
            left.append(str(path))
    if left:
        raise AbandonError(
            f"worktree {', '.join(left)} under run {root.parent.name} still holds this "
            f"unit (branch {task.branch}) — the kept unit may have been moved there; the "
            f"run is still paused — move it back to {wt} with `git worktree move` (or "
            "remove it), then re-run abandon"
        )


def _discard_own_candidate(
    repo_root: Path, run_dir: Path, story_key: str, task: StoryTask, wt: Path
) -> str | None:
    """Remove the integration candidate ``<run_dir>/candidates/<unit>`` a failed
    compose preserved for inspection, and prove it gone from disk and from git's
    list; return its path, or None when there was none (DW-659).

    The candidate is a detached throwaway the operator has decided against by
    abandoning; left registered, it would trip `_refuse_worktrees_left_under_run`.
    Refusals and order are `_discard_run_scaffold`'s. Raises AbandonError."""
    cand = candidate_worktree_path(run_dir, story_key)
    return _discard_run_scaffold(
        repo_root,
        cand,
        task,
        wt,
        what="integration candidate",
        discard=lambda: discard_candidate_worktree(repo_root, cand, run_dir),
    )


def _discard_parked_candidate(repo_root: Path, run_dir: Path, task: StoryTask, wt: Path) -> None:
    """Remove the run's parked candidate ``<run_dir>/candidate-pool/parked`` (DW-660)
    under the same refusals as the integration candidate: a pool only ever holds a
    landed compose, but a kept unit moved there by hand would otherwise be
    force-removed with its uncommitted work. Raises AbandonError."""
    _discard_run_scaffold(
        repo_root,
        candidate_pool_path(run_dir),
        task,
        wt,
        what="parked candidate",
        discard=lambda: discard_candidate_pool(repo_root, run_dir),
    )


def _discard_run_scaffold(
    repo_root: Path,
    cand: Path,
    task: StoryTask,
    wt: Path,
    *,
    what: str,
    discard: Callable[[], None],
) -> str | None:
    """Tear down the run-owned candidate worktree at ``cand`` with ``discard`` and
    prove it gone from disk and from git's list; return its path, or None when there
    was none.

    The path is derived from the run dir, never read from state. It is refused, not
    removed, when it is a link, or when the recorded unit path ``wt`` is gone: the
    kept tree may have been moved there by hand, and a copy-and-repair move mints a
    new inode and may leave HEAD detached, so neither ``task.worktree_identity`` nor
    the branch can tell it from a candidate (the operator removes whichever it is
    by hand). With ``wt`` standing — the shape a failed compose leaves, its unit
    kept — it is still refused when ``task.branch`` is checked out there. Runs
    before the unit's teardown, so a refusal leaves the unit as it was. Raises
    AbandonError."""
    target = comparable_path(cand)

    def registered() -> bool:
        try:
            listed = verify.worktree_list(repo_root)
        except verify.GitError as e:
            raise AbandonError(
                f"cannot list the worktrees of {repo_root} to discard the {what} "
                f"{cand} ({e}); the run is still paused — re-run abandon"
            ) from e
        return any(comparable_path(p) == target for p in listed)

    if not registered() and not os.path.lexists(cand):
        return None
    if is_link_like(cand) or is_link_like(cand.parent):
        # git and the rmtree fallback would both act on the link's target.
        raise AbandonError(
            f"the {what} path {cand} is a link, not a candidate this run "
            "composed; the run is still paused — inspect it, remove it by hand, then "
            "re-run abandon"
        )
    if not os.path.lexists(wt):
        raise AbandonError(
            f"{cand} may hold this unit: its recorded path {wt} is gone, so a tree "
            f"moved there cannot be told from the {what}; the run is still "
            "paused — inspect it, move it back to the recorded path with `git worktree "
            f"move` if it is the unit, or remove it by hand if it is only the {what}, "
            "then re-run abandon"
        )
    try:
        checked_out = verify.branch_checkout_path(repo_root, task.branch)
    except verify.GitError as e:
        raise AbandonError(
            f"cannot tell whether {cand} holds branch {task.branch} ({e}); the run is "
            "still paused — re-run abandon"
        ) from e
    if checked_out is not None and comparable_path(checked_out) == target:
        raise AbandonError(
            f"{cand} has this unit's branch {task.branch} checked out, so it is not "
            f"the {what}; the run is still paused — inspect it, save its work, "
            "remove it by hand, then re-run abandon"
        )
    discard()
    if os.path.lexists(cand) or registered():
        raise AbandonError(
            f"the {what} {cand} survived its removal; the run is still "
            f"paused — if it is locked, `git worktree unlock {cand}` first; then "
            f"`git worktree remove --force {cand}` and re-run abandon"
        )
    return str(cand)


def _refuse_worktrees_left_under_run(repo_root: Path, run_dir: Path, wt: Path) -> None:
    """Raise AbandonError while any worktree registered with ``repo_root`` other
    than the recorded unit path ``wt`` still sits under ``run_dir``: the guard for
    the legacy shape. A replay minted by an older binary moved its kept unit under
    its own run dir, and a tree moved again by hand leaves the recorded path absent
    — reading as already gone — while the tree, registered at its new path, still
    holds the work; a later `delete`'s rmtree of the run dir would destroy it
    unsnapshotted. Runs before the teardown (``wt`` itself is the teardown's, and
    `_verify_worktree_gone` proves its absence after), once
    `_discard_own_candidate` has removed the run's own candidate, so a refusal tears
    nothing down. A replay minted in place never holds another worktree under its
    own run dir (its tree lives in the lender), so for it this is a no-op."""
    try:
        listed = verify.worktree_list(repo_root)
    except verify.GitError as e:
        raise AbandonError(
            f"cannot list the worktrees of {repo_root} to confirm none is left under run "
            f"{run_dir.name} ({e}); the run is still paused — re-run abandon"
        ) from e
    root = comparable_path(run_dir)
    own = comparable_path(wt)
    left = [
        str(p)
        for p in listed
        if ((c := comparable_path(p)) == root or c.startswith(root.rstrip(os.sep) + os.sep))
        and c != own
    ]
    if left:
        raise AbandonError(
            f"worktree {', '.join(left)} is still registered under run {run_dir.name}'s "
            "directory — the kept unit may have been moved there; the run is still "
            f"paused — move it back to {wt} with `git worktree move` (or remove it), "
            "then re-run abandon"
        )
