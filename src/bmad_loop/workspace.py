"""Where code+git work happens, decoupled from where run state lives.

A Workspace pairs the directory sessions run in (and git operates on) with the
artifact paths rebased onto it. Run state (run_dir, journal, state.json) always
lives in the main repo and is passed separately — it never moves.

- isolation = none → Workspace.default(paths): root = paths.repo_root, behavior
  identical to operating directly on the project.
- isolation = worktree → per unit: a git worktree mounted under the run dir
  (.bmad-loop/runs/<run_id>/worktrees/, which `bmad-loop init` gitignores, so it
  stays invisible to the main checkout's `git status`), with paths rebased onto
  it — a project nested inside `repo_root` keeps its offset there (DW-379), while
  `root` stays the checkout root either way. Sessions run in `paths.project`, not
  `root`: each coding CLI finds its hook config and skills from its cwd (DW-484). open_unit_workspace /
  close_unit_workspace manage the branch + worktree lifecycle; the engine merges
  the unit branch back into the target branch from the main repo between units.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from . import verify
from .bmadconfig import ProjectPaths
from .platform_util import safe_ref_segment, safe_segment
from .recovery_flow import PRESERVE_REF_PROBE_LIMIT, attempt_preserve_ref_name

# Per-unit worktrees live under the run dir (.bmad-loop/runs/<run_id>/worktrees/),
# which `bmad-loop init` already gitignores — so unit checkouts never show up as
# untracked files in the main checkout. Crucially they must NOT live under .git/:
# a cwd inside .git/ is treated as git-internal by the coding CLIs (Claude Code),
# which then refuse to load the project's bmad-loop-* skills — breaking every
# worktree session (`Unknown command: /bmad-build-auto`).
WORKTREE_DIRNAME = "worktrees"


def unit_worktrees_dir(run_dir: Path) -> Path:
    """The parent dir holding this run's per-unit worktrees."""
    return run_dir / WORKTREE_DIRNAME


# Integration candidates — throwaway DETACHED worktrees a unit's commit is composed
# onto the latest target in before the target fast-forwards to the result — live
# beside the unit mounts, under the run dir for the same reasons.
CANDIDATE_DIRNAME = "candidates"


def candidate_worktrees_dir(run_dir: Path) -> Path:
    """The parent dir holding this run's integration-candidate worktrees."""
    return run_dir / CANDIDATE_DIRNAME


def candidate_worktree_path(run_dir: Path, unit_key: str) -> Path:
    """Where `unit_key`'s integration candidate is composed. Derived, never stored:
    the same segment function `open_unit_workspace` uses for the unit's mount."""
    return candidate_worktrees_dir(run_dir) / safe_segment(unit_key)


# The candidate pool: at most one parked candidate worktree per run, which the
# next compose re-points instead of checking the target out afresh
# (`open_candidate_worktree`). It sits beside ``candidates/``, never under it: any
# segment name there could collide with ``safe_segment(unit_key)``. Never stored in
# run state; derived from the run dir like the candidate paths. The engine drops
# it on leaving its run loop (`WorktreeFlow.drop_candidate_pool`); a killed
# process skips that, and the next compose adopts it (it only ever held a landed
# compose) or trim/abandon removes it.
CANDIDATE_POOL_DIRNAME = "candidate-pool"


def candidate_pool_dir(run_dir: Path) -> Path:
    """The parent dir holding this run's parked integration candidate."""
    return run_dir / CANDIDATE_POOL_DIRNAME


def candidate_pool_path(run_dir: Path) -> Path:
    """Where a successfully composed candidate is parked between integrations."""
    return candidate_pool_dir(run_dir) / "parked"


def _rmtree_confined(wt: Path, run_dir: Path, *, root: Path | None = None) -> bool:
    """rmtree `wt` only when it resolves to a strict descendant of ``root`` (by
    default this run's worktrees dir); returns whether deletion was attempted. The
    teardown fallbacks reach for rmtree with paths that can arrive from persisted
    task state (`task.worktree_path` via discard_worktree and `_reopen_unit`), and
    rmtree — unlike `git worktree remove` — performs no validation of its own, so a
    corrupt or hand-edited state entry must not be able to point it at the repo
    root or anywhere else outside the run's scaffolding (same doctrine as
    runs.reconcile_orphan_worktrees / resolve_run_dir)."""
    try:
        root = (unit_worktrees_dir(run_dir) if root is None else root).resolve()
        target = wt.resolve()
        target.relative_to(root)
    except (ValueError, OSError):
        return False
    if target == root:
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True


@dataclass(frozen=True)
class Workspace:
    root: Path  # where code and git work happens
    # artifact paths rebased onto `root`; under isolation `paths.project` is the
    # mount project (`root` itself, or `root/<offset>` for a nested project), and
    # `paths.project` is where sessions run (cwd), in place too (DW-484)
    paths: ProjectPaths

    @classmethod
    def default(cls, paths: ProjectPaths) -> Workspace:
        """The zero-config workspace: work happens in the repo root in place."""
        return cls(root=paths.repo_root, paths=paths)


@dataclass(frozen=True)
class UnitWorkspace:
    """A per-unit worktree workspace plus the bookkeeping needed to merge it
    back and tear it down from the main repo."""

    workspace: Workspace  # rebased onto the worktree dir
    repo_root: Path  # the main repo (where merges + worktree removal happen)
    branch: str  # the unit branch checked out in the worktree
    path: Path  # the worktree dir
    baseline: str  # commit the worktree was cut from (for failed-diff capture)
    # the target revision this mount was cut from (`pinned_base`); for
    # branch_per="run" `baseline` is the caught-up run tip instead, so it cannot serve
    dispatch_base: str = ""


def unit_branch_name(
    run_id: str, unit_key: str, branch_per: str, *, epic_segment: str | None = None
) -> str:
    """branch_per=run shares one branch across the whole run; branch_per=story
    gives each unit its own branch — ``bmad-loop/<run>/<unit>``, or
    ``bmad-loop/<run>/<epic>/<unit>`` when the work source names the unit's epic
    (``epic_segment``: tickets mode passes the epic slug; None keeps the
    two-segment name every other mode uses).

    Both segments are ref-sanitized: `--run-id` is user-suppliable and a unit key is
    a sprint-board / ledger id, so either can carry ref-illegal sequences (`:`, `..`,
    `@{`, a trailing `.lock`) that git rejects at branch-creation time. Clean ids —
    every auto-generated run id and every conventional story key — pass through
    byte-identical. This is the single source of the name: `open_unit_workspace` is
    the sole caller and stores the result on `task.branch`, which every consumer
    (`_merge_local`, `discard_worktree`, `close_unit_workspace`) reuses.
    """
    if branch_per == "run":
        return f"bmad-loop/{safe_ref_segment(run_id)}"
    if epic_segment:
        return (
            f"bmad-loop/{safe_ref_segment(run_id)}/{safe_ref_segment(epic_segment)}/"
            f"{safe_ref_segment(unit_key)}"
        )
    return f"bmad-loop/{safe_ref_segment(run_id)}/{safe_ref_segment(unit_key)}"


def orphan_preserve_ref_name(run_id: str, head: str, *, kind: str = "orphan") -> str:
    """Canonical snapshot ref for the uncommitted state of an orphaned mount.

    Lives under ``refs/attempt-preserve-dirty/`` — the SAME family
    :func:`verify.prune_preserve_dirty_refs` bounds with ``scm.preserve_keep`` at
    every run start — so an orphan snapshot is retained and expired on exactly
    the terms a rollback snapshot is, and no new unbounded ref family exists. The
    ``-orphan`` suffix keeps it from ever colliding with a rollback's
    ``{slug}-{baseline}-{attempt}`` shape, whose last segment is an integer.

    ``kind`` sets that suffix: ``"abandon"`` names the snapshot
    :func:`preserve_abandoned_unit` parks before `resolve --abandon` removes a
    replay run's kept worktree (DW-535). Any non-integer word keeps the
    no-collision property.
    """
    return f"refs/attempt-preserve-dirty/{safe_ref_segment(run_id)}-{head[:8]}-{kind}"


def _orphan_owned_rels(wt: Path, paths: ProjectPaths, spec_file: str | None) -> tuple[str, ...]:
    """The mount-relative paths of the orchestrator's OWN artifacts inside an
    orphaned mount at ``wt`` — the deferred-work ledger, the sprint board and the
    accepted spec — for :func:`verify.snapshot_worktree`'s ``force_include``.

    Without this the orphan snapshot cannot see them at all. Its untracked
    candidates come from ``verify.untracked_files``, i.e. ``git ls-files --others
    --exclude-standard``, which excludes IGNORED files by contract — and these three
    are ignored inside every mount by construction: ``WorktreeFlow`` seeds them into
    a checkout that carries tracked files only, and folds every seeded rel into the
    worktree-local ``info/exclude`` so the unit's ``git add -A`` cannot ride them
    onto the merge. So the mount holds the only copy, the reclaim's
    ``worktree_remove(force=True)`` deletes it, and an orphan never merges — no
    carry runs and no replay handle survives (`_replay_unlatched_ledger_carries`
    gates on ``task.worktree_path``, cleared when the flip releases the mount).
    Worse, over a CLEAN tracked tree ``snapshot_worktree`` returns ``None``, so the
    loss came with no ref, no ``on_orphan_preserved`` callback and no journal line.

    Deliberately NARROW: naming every ignored path instead would park the seeded
    ``_bmad/`` tree, the adapters' MCP configs and venv residue into a
    ``refs/attempt-preserve-dirty/*`` object that ``scm.preserve_keep`` retains 20
    deep. Refusing the reclaim instead is no remedy either — every mount has
    shielded ignored files by construction, so the flip-back path would never work
    again.

    Derived from ``paths`` rebased onto the mount, and each candidate is included
    only when it is present there as a REGULAR FILE inside the mount root: the
    ``git add -f`` in ``snapshot_worktree`` is a repair write that raises (and so
    refuses the remount) on a path it cannot stage. ``resolve()`` decides
    containment, so a candidate that lands outside the mount drops out.

    Each candidate is judged ALONE, which is the whole point of the per-candidate
    ``try``. An artifacts dir configured outside the project tree is a supported
    shape, and ``ProjectPaths.rebased`` deliberately leaves it unmoved there
    ("configured outside the project tree; doesn't move"): the ledger and the board
    then resolve outside the mount and SHOULD drop, because they are shared rather
    than per-checkout and the reclaim cannot destroy them. The spec must not drop
    with them — ``WorktreeFlow._accepted_spec_seed`` lays it INSIDE the mount
    whatever the artifacts dir is doing, so there it is still the only copy. A
    single ``try`` around the loop returned ``()`` for all three the moment the
    first candidate raised, making this fix silently inert in exactly that
    configuration — the same silence it exists to remove.

    Naming DEGRADES to ``()`` only on a setup fault (the mount path or the rebase
    itself), in ``WorktreeFlow._ledger_seed``'s style: this function decides which
    rels are orchestrator-owned, and an unanswerable question about that is not
    evidence of work to lose. The #340 gate stays where the capture is — a rel this
    DOES name that git then cannot stage raises and leaves the orphan standing.
    """
    # Setup only: a fault here has no per-candidate meaning, so it voids the answer.
    try:
        root = wt.resolve()
        mounted = paths.rebased(wt)
    except (OSError, RuntimeError):
        return ()
    spec_candidate: Path | None = None
    if spec_file and not Path(spec_file).is_absolute():
        try:
            spec_candidate = verify.resolve_spec_path(spec_file, mounted)
        except OSError:
            # That probe decides between its two locations with `is_file()`, which
            # re-raises EACCES through 3.13 (3.14 returns False instead — neither is
            # relied on). An unreadable probe drops the SPEC leg alone.
            spec_candidate = None
    candidates = [mounted.deferred_work, mounted.sprint_status]
    if spec_candidate is not None:
        candidates.append(spec_candidate)
    rels: list[str] = []
    for candidate in candidates:
        # Per candidate, never shared: one path that is out-of-mount, unreadable or a
        # broken link drops ITSELF. A single try around the loop would have the
        # out-of-tree artifacts dir — a supported configuration whose ledger and board
        # correctly drop — take the spec down with them, and the spec IS in the mount.
        try:
            target = candidate.resolve()
            if not target.is_file():
                continue
            rel = target.relative_to(root).as_posix()
        except (OSError, RuntimeError, ValueError):
            continue
        if rel and rel != "." and rel not in rels:
            rels.append(rel)
    return tuple(rels)


def _preserve_orphan_state(
    repo_root: Path,
    wt: Path,
    run_id: str,
    unit_key: str,
    paths: ProjectPaths,
    spec_file: str | None,
    on_orphan_preserved: Callable[[str, str], None] | None,
    *,
    kind: str = "orphan",
) -> None:
    """Park the uncommitted work an orphaned mount at ``wt`` still holds before the
    reclaim force-removes it. ``kind`` is the ref suffix
    (:func:`orphan_preserve_ref_name`); :func:`preserve_abandoned_unit` reuses the
    capture (:func:`_snapshot_orphan`) with ``"abandon"`` behind a stricter guard
    that raises. See the reclaim comment in :func:`open_unit_workspace`
    for why an orphan can stand at this path at all.

    Three-way guard before any git runs *in* ``wt``: the path exists, it is one of
    ``repo_root``'s registered linked worktrees, AND git invoked there reports that
    exact toplevel (:func:`verify.worktree_is_registered`). The run dir lives INSIDE
    the project checkout, so a leftover plain directory (rmtree fallback residue, an
    operator's copy) would otherwise make ``git status``/``add`` address the
    PROJECT's own working tree and park — or worse, report as the orphan's — the
    user's uncommitted edits. Anything that fails the guard is left to the reclaim
    exactly as before this gate existed.

    ``baseline_untracked=[]``, not ``None``: a mount is a fresh checkout, so every
    non-ignored untracked file in it was run-created (seeded skill/config files are
    shielded as ignored, see ``provision_worktree``) and there is no pre-existing
    user file to protect — ``None`` would park the tracked edits and silently drop
    every untracked file, which for a run that writes new modules is most of the
    work. The snapshot is taken against the orphan's OWN ``HEAD`` (before any story
    branch reset below moves that ref) so the parked commit is parented at the tree
    the orphan actually diverged from and holds only what was uncommitted.

    ``[]`` is nonetheless the MAXIMALLY preserving value and still not enough: the
    parked set is the derived difference ``untracked_files(repo) -
    baseline_untracked``, and ``untracked_files`` excludes ignored paths by
    contract. The orchestrator's own artifacts are ignored inside every mount by
    construction, so they need the narrow ``force_include``
    :func:`_orphan_owned_rels` derives — which is also what makes a CLEAN tracked
    tree stop being a silent total loss, since the forced ``add`` is what lifts the
    snapshot tree above HEAD.

    An orphan holding nothing in either set is a no-op (no ref, no callback). A
    capture failure raises :class:`verify.GitError` and so refuses the remount
    (#340: a capture failure over a tree with something to lose is a gate, not a
    footnote) — the orphan is left standing for manual recovery, and the caller's
    ``worktree-open-failed`` path defers the unit. ``OSError`` from the snapshot's
    temp index is folded into that same refusal rather than escaping untyped.
    """
    if not wt.exists() or not verify.worktree_is_registered(repo_root, wt):
        return
    parked = _snapshot_orphan(repo_root, wt, run_id, unit_key, paths, spec_file, kind)
    if parked is not None and on_orphan_preserved is not None:
        on_orphan_preserved(str(wt), parked)


def _snapshot_orphan(
    repo_root: Path,
    wt: Path,
    run_id: str,
    unit_key: str,
    paths: ProjectPaths,
    spec_file: str | None,
    kind: str,
) -> str | None:
    """The capture half of :func:`_preserve_orphan_state`, without its guard: the
    caller has already proved ``wt`` is a registered linked worktree. Returns the
    snapshot ref, or ``None`` over a tree with nothing to park. Raises
    :class:`verify.GitError`."""
    try:
        head = verify.rev_parse_head(wt)
        return verify.snapshot_worktree(
            wt,
            _free_snapshot_ref(repo_root, orphan_preserve_ref_name(run_id, head, kind=kind)),
            baseline_untracked=[],
            force_include=_orphan_owned_rels(wt, paths, spec_file),
        )
    except OSError as e:
        raise verify.GitError(
            f"cannot snapshot orphaned worktree {wt} for {unit_key} before reclaim: {e}"
        ) from e
    except verify.GitError as e:
        raise verify.GitError(
            f"cannot snapshot orphaned worktree {wt} for {unit_key} before reclaim "
            f"(left standing; recover by hand): {e}"
        ) from e


def _free_snapshot_ref(repo_root: Path, base_ref: str) -> str:
    """``base_ref``, or its first free ``-r<n>`` serial when it is taken. The same
    bounded serial probe as RecoveryFlow.preserve_attempt_worktree: a second
    orphaning of the same HEAD (flip, flip back, flip again with nothing committed
    in between) must not overwrite the first snapshot. Raises
    :class:`verify.PreserveRefExhaustedError` past ``PRESERVE_REF_PROBE_LIMIT``."""
    ref = base_ref
    serial = 2
    while verify.ref_exists(repo_root, ref):
        if serial > PRESERVE_REF_PROBE_LIMIT:
            raise verify.PreserveRefExhaustedError(
                f"no free snapshot refname for {base_ref}: "
                f"{PRESERVE_REF_PROBE_LIMIT} candidates through -r{serial - 1} "
                f"are all taken (prune refs/attempt-preserve-dirty/*, or set "
                f"scm.preserve_keep to a positive value below that limit)"
            )
        ref = f"{base_ref}-r{serial}"
        serial += 1
    return ref


def preserve_abandoned_unit(
    repo_root: Path,
    wt: Path,
    run_id: str,
    unit_key: str,
    paths: ProjectPaths,
    spec_file: str | None,
    branch: str,
) -> str | None:
    """Park the uncommitted state of a replay run's kept worktree at ``wt`` before
    `resolve --abandon` removes it (DW-535), and return the snapshot ref, or
    ``None`` when there was nothing to park.

    The orphan capture (:func:`_snapshot_orphan`): the same ``force_include`` of
    the orchestrator's own ignored artifacts, and a ref under
    ``refs/attempt-preserve-dirty/`` with the ``-abandon`` suffix, so
    ``scm.preserve_keep`` bounds it like every snapshot. The orphan path's guard
    is strict here: ``None`` authorizes the caller's teardown, whose rmtree
    fallback deletes whatever is left, so a ``wt`` that is not (or can no longer
    be shown to be) a registered linked worktree of ``repo_root`` raises rather
    than reading as "nothing to park". Any failure raises
    :class:`verify.GitError`, leaving ``wt`` standing.

    Commits on the unit ``branch`` need no capture: the abandon keeps it. Commits
    made on a DETACHED HEAD the branch does not contain do: the worktree's HEAD and
    its reflog are the only things naming them, and both go with the worktree. A
    dirty tree's snapshot is parented on that HEAD and so already keeps them; over a
    clean tree the ``-abandon`` ref gets a fresh commit of the HEAD tree parented on
    it (:func:`verify.snapshot_commit`) — not the HEAD commit itself, whose possibly
    old committer date would rank the new ref last for ``scm.preserve_keep``
    retention and get it pruned at the next run start. An ancestry check that
    cannot answer parks it too — an extra ref is the safe error. A HEAD attached
    to some other branch is kept by that branch."""
    if not wt.exists() or not verify.worktree_is_registered(repo_root, wt):
        raise verify.GitError(
            f"{wt} is not a registered git worktree of {repo_root} (or git could not "
            "confirm it), so its contents cannot be preserved"
        )
    captured = _snapshot_orphan(repo_root, wt, run_id, unit_key, paths, spec_file, "abandon")
    if captured is not None:
        return captured
    if verify.current_branch(wt) != "HEAD":
        return None
    head = verify.rev_parse_head(wt)
    if verify.is_ancestor(wt, head, f"refs/heads/{branch}"):
        return None
    ref = _free_snapshot_ref(repo_root, orphan_preserve_ref_name(run_id, head, kind="abandon"))
    verify.snapshot_commit(wt, ref, head, "abandoned detached HEAD")
    return ref


def _refuse_foreign_checkout(repo_root: Path, branch: str, wt: Path) -> None:
    """Raise ``GitError`` when ``branch`` is checked out anywhere but ``wt``.

    `verify.reset_branch_if_tip` is ``git update-ref`` — a compare-and-swap on the
    ref that does not know or care which worktree has the branch checked out. Moving
    the ref under a live checkout leaves that checkout's files and index at the old
    tip while its HEAD now reads the new one: the operator's tree suddenly looks
    modified. The checkout at ``wt`` — this unit's own deterministic mount path — is
    exempt: the reclaim force-removes it right after, so nothing observes the skew.

    ``wt`` is already resolved by the caller; git's registered path is resolved the
    same way so the two compare lexically on canonical spellings. A registered path
    that cannot be resolved (gone, a permission fault, a symlink loop) is treated as
    foreign: it is not provably ours, and the failure mode of a wrong "ours" is a
    silently desynced checkout, so the doubt refuses.
    """
    holder = verify.branch_checkout_path(repo_root, branch)
    if holder is None:
        return
    try:
        resolved = holder.resolve()
    except (OSError, RuntimeError, ValueError) as e:
        raise verify.GitError(
            f"unit branch {branch} is checked out at {holder}, which cannot be "
            f"resolved ({e}); refusing to move the branch under a checkout that is "
            f"not this unit's mount path {wt}"
        ) from e
    if resolved != wt:
        raise verify.GitError(
            f"unit branch {branch} is checked out at {holder}, not at this unit's "
            f"mount path {wt}; the remount would move the branch under that checkout. "
            f"Detach it (git -C {holder} checkout --detach) or remove it "
            f"(git worktree remove {holder}) before remounting"
        )


def open_unit_workspace(
    repo_root: Path,
    paths: ProjectPaths,
    run_id: str,
    unit_key: str,
    base: str,
    branch_per: str,
    run_dir: Path,
    *,
    spec_file: str | None = None,
    on_orphan_preserved: Callable[[str, str], None] | None = None,
    epic_segment: str | None = None,
) -> UnitWorkspace:
    """Mount a fresh worktree for `unit_key` and return its rebased workspace.

    The worktree is mounted under the run dir (see unit_worktrees_dir), not under
    .git/. A new unit branch is cut from a pinned resolution of ``base``. Existing
    story-scoped branches are abandoned-attempt state: commits unique to their
    named tip are parked under ``attempt-preserve/*``, then the story branch is
    compare-and-swap reset to the pinned base before remount.

    Existing run-scoped branches are cumulative and reattach carrying every unit
    landed so far — but at a tip *caught up to the pinned base*, not blindly at
    their own tip. The target can advance while the run branch is unmounted (live
    policy flips isolation off, a story lands in place on the target, policy flips
    back), and a remount at the stale tip would develop the next unit without that
    story: ``merge_strategy = "ff"`` then refuses integration, the other strategies
    merge stale work. Three shapes, decided on pinned shas: the run tip already
    contains the base — mount as-is; the run tip is an ancestor of the base — the
    run branch is compare-and-swap fast-forwarded to the base BEFORE the mount, so
    the mount comes up at the base; the two diverged — mount at the tip and merge
    the base into the run branch inside the fresh mount. Divergence is the NORMAL
    serial-unit shape under ``merge_strategy = "squash"`` (the target receives a
    squash commit that does not contain the run tip), and identical content on both
    sides merges clean. A conflicting merge is aborted, the just-created mount is
    dropped, and :class:`verify.GitError` is raised: the run branch tip is unchanged
    and an operator must reconcile. The returned ``baseline`` is read AFTER that
    catch-up, so the attempt baseline is the tree the session actually starts from.

    Whatever already occupies the deterministic mount path is reclaimed first. If
    it is a registered worktree of ``repo_root`` (an orphan left standing by an
    isolation flip, see the reclaim comment) its *uncommitted* state — tracked edits,
    run-created untracked files, and the orchestrator-owned artifacts the mount
    shields as ignored (ledger, board, and the ``spec_file`` binding when one is
    passed; see :func:`_orphan_owned_rels`) — is parked under
    ``refs/attempt-preserve-dirty/<run>-<head>-orphan`` before the force-remove; an
    orphan holding none of them parks nothing. ``on_orphan_preserved`` (worktree
    path, ref) fires once per parked snapshot so a caller with a journal can record it —
    ``open_unit_workspace`` has none, in the style of ``close_unit_workspace``'s
    ``on_teardown_degraded``. A snapshot that cannot be written refuses the remount
    (raises ``GitError``) and leaves the orphan standing.

    Both ref moves — the story reset and the run fast-forward — are refused up front
    when the branch is checked out anywhere other than that mount path (an operator
    moved a retained recovery worktree, or holds the branch in the main checkout):
    the compare-and-swap would move the ref under a live checkout and the mount
    would then fail on the held branch anyway. See `_refuse_foreign_checkout`.
    """
    branch = unit_branch_name(run_id, unit_key, branch_per, epic_segment=epic_segment)
    unresolved_wt = unit_worktrees_dir(run_dir) / safe_segment(unit_key)
    try:
        wt = unresolved_wt.resolve()
    except (OSError, RuntimeError, ValueError) as e:
        raise verify.GitError(
            f"cannot resolve worktree mount path for {unit_key} ({unresolved_wt}): {e}"
        ) from e
    # Pin every moving input before the first mutation. A story branch is an
    # attempt-local name: reclaim preserves any commits unique to its old tip,
    # then resets it to the requested base with compare-and-swap semantics. A run
    # branch is cumulative and keeps its own history across remounts, catching up
    # to the pinned base below rather than being reset to it.
    pinned_base = verify.rev_parse_revision(repo_root, base)
    branch_tip: str | None = None
    if verify.branch_exists(repo_root, branch):
        branch_tip = verify.rev_parse_revision(repo_root, f"refs/heads/{branch}")
        # Both ref moves below (the story reset, the run fast-forward) are
        # `update-ref` compare-and-swaps that do not care which checkout holds the
        # branch. The orphan AT `wt` is fine — the reclaim removes it right after —
        # but a checkout anywhere ELSE (an operator `git worktree move`d a retained
        # recovery mount, or checked the branch out in the main tree) would be left
        # with its files and index at the old tip under a ref that moved, and the
        # `worktree_add` that follows fails anyway on the held branch. Refuse
        # before any mutation instead.
        _refuse_foreign_checkout(repo_root, branch, wt)
    # Park an orphan's uncommitted state FIRST — before the story reset below moves
    # the ref the orphan's HEAD points at, so the snapshot is parented at the tree
    # the orphan actually holds and captures only what was never committed.
    _preserve_orphan_state(repo_root, wt, run_id, unit_key, paths, spec_file, on_orphan_preserved)
    if branch_tip is not None and branch_per == "story":
        commits = verify.commits_above(repo_root, pinned_base, branch_tip)
        if commits:
            preserve_ref = attempt_preserve_ref_name(run_id, branch_tip)
            verify.preserve_commits(
                repo_root,
                pinned_base,
                preserve_ref,
                commits=commits,
                revision=branch_tip,
            )
        verify.reset_branch_if_tip(repo_root, branch, pinned_base, branch_tip)
    wt.parent.mkdir(parents=True, exist_ok=True)
    # Reclaim whatever still occupies this unit's mount point before adding.
    # `wt` and `branch` are both DETERMINISTIC in (run_id, unit_key, run_dir), so a
    # re-mount targets the exact path a previous mount used — and `worktree_add`
    # refuses a target that exists or a branch checked out elsewhere, which makes a
    # leftover registration a hard `GitError` rather than a recoverable state.
    # `engine._release_orphaned_mount` reaches that shape by design: when live policy
    # leaves isolation it releases the mount's state and clears the task's claim but
    # deliberately LEAVES the directory standing (the journal names it, "retained for
    # recovery"), so a later flip back to `worktree` re-derives this same path and
    # used to be unrecoverable through the normal run flow. Reclaiming here rather
    # than deleting at the flip keeps that preservation intact for the in-place run
    # and spends the orphan only when a mount actually needs its path.
    #
    # "Retained for recovery" is only honest if the reclaim does not itself destroy
    # what was retained: the force-remove below discards the orphan's uncommitted
    # files irreversibly (even under `keep_failed = true`, which governs teardown
    # after a session, not this pre-mount reclaim), while the story-branch block
    # above preserves committed work alone. `_preserve_orphan_state` closes that
    # gap — a snapshot ref for anything uncommitted, taken before this line.
    #
    # The BRANCH is deliberately not passed: `discard_worktree` would force-delete it.
    # A run-scoped name carries commits earlier units landed; a story-scoped name has
    # already been safely reset above. Dropping only the worktree frees the checkout
    # that blocks `worktree_add` without introducing a second ref mutation here.
    discard_worktree(repo_root, str(wt), "", run_dir=run_dir)
    catch_up_base: str | None = None
    if branch_tip is not None:
        if branch_per == "run" and not verify.is_ancestor(repo_root, pinned_base, branch_tip):
            if verify.is_ancestor(repo_root, branch_tip, pinned_base):
                # The base strictly advanced past the run tip: fast-forward the run
                # branch (compare-and-swap on the pinned tip) so the mount comes up
                # at the base. No mount holds the branch here — the occupancy
                # check above refused any checkout other than the one at ``wt``,
                # and the reclaim released that — so the ref move cannot desync a
                # checkout.
                verify.reset_branch_if_tip(repo_root, branch, pinned_base, branch_tip)
            else:
                catch_up_base = pinned_base  # diverged: merge inside the fresh mount
        verify.worktree_add(repo_root, wt, branch, create=False)
        if branch_per == "story":
            try:
                mounted_tip = verify.rev_parse_head(wt)
                current_tip = verify.rev_parse_revision(repo_root, f"refs/heads/{branch}")
                if mounted_tip != pinned_base or current_tip != pinned_base:
                    raise verify.GitError(
                        f"story branch {branch} moved after reclaim reset: "
                        f"expected {pinned_base}, mounted {mounted_tip}, current {current_tip}"
                    )
            except (verify.GitError, OSError):
                # The branch may have moved after the reset CAS but before checkout.
                # Drop only the mount we just created; the rival ref is evidence and
                # must not be reset or deleted by this failure cleanup.
                discard_worktree(repo_root, str(wt), "", run_dir=run_dir)
                raise
        if catch_up_base is not None:
            try:
                verify.merge_branch(
                    wt,
                    catch_up_base,
                    strategy="merge",
                    message=f"Merge {base} ({catch_up_base[:12]}) into {branch}",
                )
            except verify.GitError as e:
                # `merge_branch` has already aborted a merge that started. Drop only
                # the mount we just created (the run branch keeps its pinned tip)
                # and refuse: the run branch and the target have diverged in a way
                # only an operator can reconcile.
                discard_worktree(repo_root, str(wt), "", run_dir=run_dir)
                raise verify.GitError(
                    f"run branch {branch} at {branch_tip[:12]} diverged from {base} at "
                    f"{catch_up_base[:12]} and the catch-up merge failed; reconcile the "
                    f"run branch by hand before remounting: {e}"
                ) from e
    else:
        verify.worktree_add(repo_root, wt, branch, base=pinned_base, create=True)
    # A story checkout was already verified against the pinned base above.  Do
    # not re-read its symbolic HEAD after that boundary: a rival ref move in this
    # final window would record unverified history as the attempt baseline even
    # though the mounted index and files still represent ``pinned_base``. A run
    # checkout is read here, AFTER the fast-forward/merge catch-up above, so the
    # baseline is the tree the session actually starts from.
    baseline = pinned_base if branch_per == "story" else verify.rev_parse_head(wt)
    return UnitWorkspace(
        workspace=Workspace(root=wt, paths=paths.rebased(wt)),
        repo_root=repo_root,
        branch=branch,
        path=wt,
        baseline=baseline,
        dispatch_base=pinned_base,
    )


def close_unit_workspace(
    unit: UnitWorkspace,
    *,
    success: bool,
    keep_failed: bool,
    run_dir: Path,
    unit_key: str,
    delete_branch: bool = True,
    detach_kept: bool = False,
    diff_max_file_bytes: int | None = None,
    on_teardown_degraded: Callable[[str], None] | None = None,
    forensic_extra: str = "",
    root: Path | None = None,
) -> Path | None:
    """Tear down (or preserve) a unit's worktree.

    On failure the unit's full diff against its baseline is written to
    `run_dir/failed/<unit_key>/changes.patch` for forensics; when keep_failed is
    set the worktree + branch are left mounted for inspection and nothing else
    happens. On success (or failure without keep_failed) the worktree is removed
    and, if delete_branch, the branch deleted. Returns the patch path it wrote,
    or None.

    Invariant: the teardown tail is post-merge/post-capture housekeeping — the
    unit's content is already safe (merged on success, patch-captured on failure)
    before it runs, so no git teardown failure escapes it. Every `GitError` from
    the worktree removal or branch deletion degrades to a call of
    on_teardown_degraded (given the failure message) instead of crashing the run;
    a clean or force-retried removal is silent (see the teardown tail below).
    Before the removal, each worktree-private submodule clone it will destroy is
    reported the same way (private_submodule_clone_degrades) — never on the keep
    arm, which removes nothing. A
    failed diff *capture* breaks the tail's premise instead — the worktree would
    then hold the only copy of the unit's changes — so it is reported the same
    way but preserves the worktree + branch rather than tearing them down. The
    callback itself is the caller's (the engine's `journal.append`, whose OSError
    is engine-wide journal semantics, deliberately unguarded here).

    detach_kept (branch_per=run only): when keep_failed preserves the worktree,
    detach its HEAD so the shared run branch it holds is freed for the next unit
    to mount — otherwise every later unit's `git worktree add` collides on the
    already-checked-out branch. Best effort; see the keep_failed branch below.

    diff_max_file_bytes caps the per-untracked-file size in that forensic patch
    (None = no cap); see verify.capture_diff.

    forensic_extra (failure only) is appended to the captured diff before it is
    written — the caller's record of changes `git diff` cannot see, such as a
    story's edit to a skip-worktree-pinned hook config (DW-479). A non-empty extra
    writes the patch even when the git diff is empty or its capture failed.

    root confines the rmtree fallback (see _rmtree_confined): None is this run's
    worktrees dir; a coordinator passes the lending worker run's worktrees dir
    for a unit it adopted in place (`WorktreeFlow.mount_confinement_root`).
    """
    patch: Path | None = None
    if not success:
        capture_err: verify.GitError | None = None
        try:
            diff = (
                verify.capture_diff(unit.path, unit.baseline, max_file_bytes=diff_max_file_bytes)
                if unit.baseline
                else ""
            )
        except verify.GitError as e:
            capture_err = e
            diff = ""
        if forensic_extra:
            if diff and not diff.endswith("\n"):
                diff += "\n"
            diff += forensic_extra
        if diff:
            patch = run_dir / "failed" / safe_segment(unit_key) / "changes.patch"
            patch.parent.mkdir(parents=True, exist_ok=True)
            patch.write_text(diff, encoding="utf-8")
        if capture_err is not None and on_teardown_degraded is not None:
            # the forensic patch is the only copy of a dropped unit's changes; a
            # failed capture means the teardown below would destroy them, so the
            # unit is preserved as if keep_failed (the `or` on the branch below).
            on_teardown_degraded(
                f"diff capture failed for {unit.path}: {capture_err}; "
                "worktree and branch preserved (uncaptured changes)"
            )
        if keep_failed or capture_err is not None:
            if detach_kept:
                # branch_per=run shares one branch across the run; a kept worktree
                # left checked out on it blocks every later unit's `git worktree
                # add` (git refuses a branch checked out elsewhere). Detach HEAD to
                # free the shared branch name while preserving the working tree,
                # uncommitted changes, and the branch ref (still at the kept commit)
                # for inspection. Best effort: on failure the later unit still
                # surfaces the collision via the worktree-open-failed defer path.
                try:
                    verify.checkout_detach(unit.path)
                except verify.GitError:
                    pass
            return patch  # leave the worktree mounted (branch detached if shared)

    # success, or a failure we are not keeping: remove the worktree. A failed
    # tree is dirty, so force; a successful unit was committed + merged, so its
    # tree is clean, but force is harmless and tolerant of stray artifacts.
    # First record what the forced removal destroys that neither the merge nor
    # the patch carried: a submodule clone private to this worktree's admin dir.
    if on_teardown_degraded is not None:
        for line in private_submodule_clone_degrades(unit.repo_root, unit.path):
            on_teardown_degraded(line)
    try:
        verify.worktree_remove(unit.repo_root, unit.path, force=not success)
    except verify.GitError as first_err:
        try:
            # Ordinary dirty-tree case: the plain remove refused stray untracked
            # artifacts, which --force clears. Not a degradation — stay silent.
            verify.worktree_remove(unit.repo_root, unit.path, force=True)
        except verify.GitError as retry_err:
            # gh-139 fingerprint the retry CAN'T fix: a process the just-ended
            # session left running (e.g. pytest recreating `.pytest_cache`) makes
            # the plain remove fail with ENOTEMPTY (first_err), and by then git has
            # already deleted its admin entry `.git/worktrees/<id>` — so the --force
            # retry fails with "is not a working tree" (retry_err). Force can't
            # restore a dropped admin entry, so fall back to git's own reclaim path
            # (plain rmtree + prune) and degrade to a warning: the content already
            # landed, so this is housekeeping, not a run failure. Both git errors
            # go into the message — each half of the fingerprint is diagnostic.
            # The rmtree is confined to the run's worktrees dir (or the lending
            # worker's, `root`): on resume the path comes from persisted state
            # (_reopen_unit), which git validates but rmtree would not.
            removed = _rmtree_confined(unit.path, run_dir, root=root)
            verify.worktree_prune(unit.repo_root)
            msg = (
                f"worktree remove failed for {unit.path} ({first_err}); "
                f"force retry failed ({retry_err}); fell back to rmtree+prune"
            )
            if not removed:
                where = f"worktrees dir {root}" if root is not None else "this run's worktrees dir"
                msg += f" (rmtree refused: {unit.path} resolves outside {where})"
            elif unit.path.exists():
                # rmtree lost the race too (the writer recreated files under it):
                # the dir survives under the gitignored run dir and is reclaimed
                # later by trim_run_dir / clean — note it, don't block on it.
                msg += f" (dir still present: {unit.path})"
            if on_teardown_degraded is not None:
                on_teardown_degraded(msg)
    try:
        if delete_branch and verify.branch_exists(unit.repo_root, unit.branch):
            # the unit's content is already on the target branch (success) or saved
            # to a patch (failure), so a force delete loses nothing — and squash
            # merges leave the branch looking "unmerged" to `git branch -d`.
            # prune above frees a branch whose worktree dir was rmtree'd, so this
            # still runs after a degraded removal.
            verify.delete_branch(unit.repo_root, unit.branch, force=True)
    except verify.GitError as e:
        # second crash door in this teardown tail: branch deletion is likewise
        # post-merge housekeeping, so degrade it rather than raise past here.
        if on_teardown_degraded is not None:
            on_teardown_degraded(f"branch delete failed for {unit.branch}: {e}")
    return patch


def _git_path_out(repo: Path, *args: str) -> tuple[int, str]:
    """``(rc, stdout)`` of one path-valued git query in ``repo``, decoded with
    ``os.fsdecode`` (a path is bytes) minus exactly git's own terminating
    newline (a path's own trailing whitespace is data)."""
    proc = verify.git_bytes(repo, *args)
    return proc.returncode, os.fsdecode(proc.stdout).removesuffix("\n")


def _git_path_checked(repo: Path, *args: str) -> str:
    """`_git_path_out`'s value, raising `verify.GitError` (the command and git's
    output) on a nonzero rc — for a query whose refusal is a fault, not an answer."""
    proc = verify.git_bytes(repo, *args)
    if proc.returncode != 0:
        detail = os.fsdecode(proc.stdout + proc.stderr).strip()
        raise verify.GitError(f"git {' '.join(args)} failed in {repo}: {detail}")
    return os.fsdecode(proc.stdout).removesuffix("\n")


def _admin_dir_gone(wt: Path) -> bool:
    """Whether ``wt`` provably has no admin dir for a teardown to destroy: no
    ``.git`` at all (not a checkout), or a ``.git`` gitfile naming a dir that no
    longer exists (git already dropped the worktree's admin entry). Anything
    else — a ``.git`` dir, a gitfile naming a live dir, an unparseable gitfile —
    is False, so the caller's git refusal stays a fault. OSError propagates."""
    marker = wt / ".git"
    if not os.path.lexists(marker):
        return True
    if not marker.is_file():
        return False
    text = os.fsdecode(marker.read_bytes()).strip()
    if not text.startswith("gitdir:"):
        return False
    target = Path(text.removeprefix("gitdir:").strip())
    return not (target if target.is_absolute() else wt / target).exists()


def _submodule_clone_dirs(modules: Path) -> list[Path]:
    """Every submodule clone under a ``modules/`` admin dir, sorted. A clone is a
    dir holding a ``HEAD`` file and an ``objects`` dir; a submodule name may
    contain slashes, so a non-clone dir is searched further, while a clone is
    descended only through its own ``modules/`` (its nested submodules). Symlinks
    are never followed. An unreadable dir raises OSError — the caller's fault."""
    found: list[Path] = []
    pending = [modules]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            subdirs = sorted(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
        for sub in subdirs:
            if (sub / "HEAD").is_file() and (sub / "objects").is_dir():
                found.append(sub)
                nested = sub / "modules"
                if nested.is_dir() and not nested.is_symlink():
                    pending.append(nested)
            else:
                pending.append(sub)
    return sorted(found)


# How each clone line opens: a teardown's own removal, or the `git worktree prune`
# that takes an admin entry whose checkout is gone; and how a cannot-inspect line
# ends. Shared so a caller that learns a clone survived (runs.delete_run) can say so
# without re-deriving lines.
TEARDOWN_DESTROYS = "worktree teardown destroys"
PRUNE_DESTROYS = "worktree prune destroys"
DESTROYED_UNRECORDED = "any such clone is destroyed unrecorded"

# One reported clone: its dir, or None for a line saying what could not be
# inspected, and the operator-facing line.
CloneDegrade = tuple[Path | None, str]


def _head_gitlinks(cwd: Path, *git_dir: str) -> dict[str, str]:
    """``{path: sha}`` of every gitlink in the tree at HEAD, for git run in ``cwd``
    (with ``git_dir`` options, e.g. ``--git-dir <admin>``, ahead of each command);
    ``{}`` for an unborn HEAD, which records none. A failed tree read raises
    `verify.GitError`."""
    gitlinks: dict[str, str] = {}
    rc, _ = _git_path_out(cwd, *git_dir, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if rc != 0:  # an unborn HEAD records no gitlink
        return gitlinks
    proc = verify.git_bytes(cwd, *git_dir, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    if proc.returncode != 0:
        detail = os.fsdecode(proc.stdout + proc.stderr).strip()
        raise verify.GitError(f"git ls-tree HEAD failed in {cwd}: {detail}")
    for record in os.fsdecode(proc.stdout).split("\0"):
        meta, sep, path = record.partition("\t")
        fields = meta.split()
        if sep and len(fields) == 3 and fields[0] == "160000":
            gitlinks[path] = fields[2]
    return gitlinks


def _clone_degrades(
    clones: list[Path],
    modules: Path,
    wt: Path,
    gitlinks: dict[str, str],
    lead: str,
    subject_note: str,
) -> list[CloneDegrade]:
    """One record per clone in ``clones`` (under ``modules``), each line opening with
    ``lead``: the clone, its checkout path in ``wt`` (from its ``core.worktree``,
    else its name), ``wt`` plus ``subject_note``, and — when the clone holds it —
    the gitlink commit ``gitlinks`` records for that checkout path."""
    wt_res = wt.resolve()
    lines: list[CloneDegrade] = []
    for clone in clones:
        checkout = clone.relative_to(modules).as_posix()
        # the clone is addressed as a git dir: `core.worktree` is relative to it.
        # `--work-tree` overrides that setting for these read-only queries, which
        # git otherwise refuses once the checkout it names is gone.
        bare = ("--git-dir", str(clone), "--work-tree", str(clone))
        rc, worktree_raw = _git_path_out(clone, *bare, "config", "--get", "core.worktree")
        if rc == 0 and worktree_raw:
            try:
                checkout = (clone / worktree_raw).resolve().relative_to(wt_res).as_posix()
            except ValueError:
                pass  # points outside wt: keep the clone's name
        line = (
            f"{lead} worktree-private submodule clone {clone} "
            f"(checkout {checkout}) of {wt}{subject_note}"
        )
        sha = gitlinks.get(checkout)
        if sha is not None:
            held = verify.git_bytes(clone, *bare, "cat-file", "-e", f"{sha}^{{commit}}")
            if held.returncode == 0:
                line += (
                    f"; it holds gitlink commit {sha} recorded at the worktree HEAD"
                    " — unless pushed, it may exist nowhere else"
                )
        lines.append((clone, line))
    return lines


def private_submodule_clone_degrades(repo_root: Path, wt: Path) -> list[str]:
    """One operator-facing line per worktree-private submodule clone that tearing
    down the linked worktree ``wt`` is about to destroy; ``[]`` when there is none.

    A submodule initialized inside a linked worktree is cloned into that
    worktree's own admin dir (``<common-dir>/worktrees/<id>/modules/<name>``), not
    the shared ``<common-dir>/modules/``, and ``git worktree remove --force`` —
    which every unit teardown ends in, since a plain remove refuses a tree with
    submodules — deletes it, with any submodule commit nobody pushed. The loss is
    not refused or rescued here; it is recorded before it happens. Each line names
    the clone, its checkout path in ``wt``, and, when the clone holds it, the
    gitlink commit ``wt``'s HEAD records for that path.

    Never raises: a fault (GitError — including git refusing the admin-dir
    queries — OSError, RuntimeError, ValueError) is not "no clones" — it becomes
    one line saying ``wt`` could not be inspected. Nothing is reported for a
    missing ``wt``, for one whose admin dir is provably gone already
    (_admin_dir_gone: git refused, and there is nothing left to destroy), or for
    the main worktree's shared modules (admin dir equal to the common dir, as for
    a plain dir that resolves to the enclosing checkout).
    ``repo_root`` anchors nothing but the fault line's subject."""
    return [line for _, line in private_submodule_clone_records(repo_root, wt)]


def private_submodule_clone_records(repo_root: Path, wt: Path) -> list[CloneDegrade]:
    """:func:`private_submodule_clone_degrades` with each line's clone dir (None
    for the cannot-inspect line), for a caller that confirms afterwards whether
    the clone really went."""
    try:
        if not wt.is_dir():
            return []
        try:
            admin_raw = _git_path_checked(wt, "rev-parse", "--absolute-git-dir")
        except verify.GitError:
            if _admin_dir_gone(wt):
                return []  # no admin dir left for the teardown to destroy
            raise
        common_raw = _git_path_checked(wt, "rev-parse", "--git-common-dir")
        admin = Path(admin_raw).resolve()
        common = Path(common_raw)
        common = (common if common.is_absolute() else wt / common).resolve()
        if admin == common:
            return []
        modules = admin / "modules"
        if not modules.is_dir() or modules.is_symlink():
            return []
        clones = _submodule_clone_dirs(modules)
        if not clones:
            return []
        return _clone_degrades(clones, modules, wt, _head_gitlinks(wt), TEARDOWN_DESTROYS, "")
    except (verify.GitError, OSError, RuntimeError, ValueError) as e:
        return [
            (
                None,
                f"cannot inspect {wt} (worktree of {repo_root}) for worktree-private "
                f"submodule clones before its teardown ({e}); {DESTROYED_UNRECORDED}",
            )
        ]


def _gitfile_admin(wt: Path) -> Path | None:
    """The admin dir ``wt``'s ``.git`` gitfile names, resolved (a relative value
    against ``wt``); ``None`` when ``.git`` is no gitfile or names nothing.
    OSError propagates."""
    marker = wt / ".git"
    if marker.is_symlink() or not marker.is_file():
        return None
    text = os.fsdecode(marker.read_bytes()).rstrip("\r\n")
    if not text.startswith("gitdir:"):
        return None
    value = text.removeprefix("gitdir:").strip()
    return (wt / value).resolve() if value else None


def stranded_submodule_clone_records(
    repo_root: Path, probed: Iterable[Path] = (), *, checkout: Path | None = None
) -> list[CloneDegrade]:
    """One :data:`CloneDegrade` per worktree-private submodule clone held by an
    admin entry of ``repo_root`` whose checkout has no ``.git`` left; ``[]`` when
    there is none.

    A checkout removed by hand — or by an interrupted delete that took its
    ``.git`` before failing, or left behind at the old path of a renamed project —
    leaves its admin dir in place, clones included, and ``git worktree prune``
    deletes it all. That prune is repository-wide, so every such entry is
    reported, whichever run held it. :func:`private_submodule_clone_degrades`
    cannot see these clones, since there is no checkout to ask git from, so the
    admin entries are read directly: each ``<common-dir>/worktrees/<id>/gitdir``
    back-pointer names its checkout's ``.git`` (a relative one resolved against the
    admin dir, as ``worktree.useRelativePaths`` writes it). An entry whose ``.git``
    still exists is left to that checkout's own probe, and so is one whose admin
    dir the gitfile of a checkout in ``probed`` names (a checkout moved by hand,
    which that probe already reported). The gitlink commits are read from the
    admin dir's HEAD.

    ``checkout`` limits the answer to that one worktree's entry, for a caller about to
    remove it alone.

    A locked entry is reported too: git keeps it, but only until it is unlocked
    and pruned, so the caller confirms afterwards which clones really went.

    Never raises: a fault (GitError, OSError, RuntimeError, ValueError) becomes a
    record with no clone saying what could not be inspected — one entry, or all of
    them."""
    try:
        admins = verify.git_common_dir(repo_root) / "worktrees"
        if not admins.is_dir() or admins.is_symlink():
            return []
        with os.scandir(admins) as entries:
            admin_dirs = sorted(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
        claimed: set[Path] = set()
        for wt in probed:
            admin = _gitfile_admin(wt)
            if admin is not None:
                claimed.add(admin)
    except (verify.GitError, OSError, RuntimeError, ValueError) as e:
        return [
            (
                None,
                f"cannot inspect the worktree admin entries of {repo_root} for submodule "
                f"clones of checkouts already gone ({e}); {DESTROYED_UNRECORDED}",
            )
        ]
    records: list[CloneDegrade] = []
    for admin in admin_dirs:
        try:
            records.extend(_stranded_entry_records(admin, claimed, checkout))
        except (verify.GitError, OSError, RuntimeError, ValueError) as e:
            records.append(
                (
                    None,
                    f"cannot inspect worktree admin entry {admin} of {repo_root} for "
                    f"submodule clones ({e}); {DESTROYED_UNRECORDED}",
                )
            )
    return records


def _stranded_entry_records(
    admin: Path, claimed: set[Path], checkout: Path | None
) -> list[CloneDegrade]:
    """:func:`stranded_submodule_clone_records`' records for one admin entry."""
    pointer = admin / "gitdir"
    if pointer.is_symlink() or not pointer.is_file():
        return []
    back = os.fsdecode(pointer.read_bytes()).rstrip("\r\n")
    if not back:
        return []
    marker = admin / back  # an absolute back-pointer replaces the base
    if os.path.lexists(marker) or admin.resolve() in claimed:
        return []  # a live checkout: its own probe answers for it
    if checkout is not None and marker.parent.resolve() != checkout.resolve():
        return []
    modules = admin / "modules"
    if not modules.is_dir() or modules.is_symlink():
        return []
    clones = _submodule_clone_dirs(modules)
    if not clones:
        return []
    return _clone_degrades(
        clones,
        modules,
        marker.parent,
        _head_gitlinks(admin, "--git-dir", str(admin)),
        PRUNE_DESTROYS,
        ", whose checkout is already gone",
    )


def open_candidate_worktree(
    repo_root: Path,
    run_dir: Path,
    unit_key: str,
    revision: str,
    *,
    on_degraded: Callable[[str], None] | None = None,
) -> Path:
    """Mount a DETACHED worktree at ``revision`` for `unit_key`'s integration
    candidate and return its path.

    Detached so it never contends for the target branch the main checkout holds. A
    stale candidate at the same path (a crash, an earlier escalation's preserved
    one) is reclaimed first: candidates are disposable, a compose always starts
    over. The run's parked candidate (`release_candidate_worktree`), when there is
    one, is moved into place and re-pointed at ``revision`` (forced checkout,
    untracked and ignored files cleaned) instead of checking the target out afresh;
    if any step of that fails, both it and the pool are discarded, ``on_degraded``
    is handed one line, and a fresh worktree is added. Only a successful compose is
    ever parked, so a preserved failure is never adopted. Faults raise
    `verify.GitError`."""
    unresolved = candidate_worktree_path(run_dir, unit_key)
    try:
        path = unresolved.resolve()
    except (OSError, RuntimeError, ValueError) as e:
        raise verify.GitError(
            f"cannot resolve integration candidate path for {unit_key} ({unresolved}): {e}"
        ) from e
    if path.exists() or verify.worktree_is_registered(repo_root, path):
        discard_candidate_worktree(repo_root, path, run_dir)
    if _adopt_candidate_pool(repo_root, run_dir, path, revision, on_degraded):
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise verify.GitError(
            f"cannot create the integration candidate dir {path.parent}: {e}"
        ) from e
    verify.worktree_add_detached(repo_root, path, revision)
    return path


def _adopt_candidate_pool(
    repo_root: Path,
    run_dir: Path,
    path: Path,
    revision: str,
    on_degraded: Callable[[str], None] | None,
) -> bool:
    """Move the run's parked candidate to ``path`` and re-point it at ``revision``;
    True when ``path`` is then a clean worktree whose HEAD is ``revision``. False
    silently only when no pool path exists; when reuse failed (an unregistered
    pool path included) ``path`` and the pool are discarded and ``on_degraded``
    (if given) is handed one line."""
    if not os.path.lexists(candidate_pool_path(run_dir)):
        return False
    try:
        pool = candidate_pool_path(run_dir).resolve()
        if not verify.worktree_is_registered(repo_root, pool):
            raise verify.GitError(f"{pool} is not a registered worktree")
        path.parent.mkdir(parents=True, exist_ok=True)
        verify.worktree_move(repo_root, pool, path)
        verify.checkout_detach_force(path, revision)
        verify.clean_untracked_all(path)
        head = verify.rev_parse_head(path)
        if head != revision:
            raise verify.GitError(f"HEAD of {path} is {head} after its re-point, not {revision}")
    except (verify.GitError, OSError, RuntimeError, ValueError) as e:
        discard_candidate_worktree(repo_root, path, run_dir)
        discard_candidate_pool(repo_root, run_dir)
        if on_degraded is not None:
            on_degraded(
                f"cannot reuse the parked integration candidate for {path} ({e}); "
                "composing in a fresh worktree"
            )
        return False
    try:
        candidate_pool_dir(run_dir).rmdir()
    except OSError:
        pass  # already gone, or holds something else the next release discards
    return True


def release_candidate_worktree(
    repo_root: Path,
    path: Path,
    run_dir: Path,
    *,
    on_degraded: Callable[[str], None] | None = None,
) -> None:
    """Park an integration candidate that composed (and landed, or is about to be
    recomposed) for the next compose to reuse (`open_candidate_worktree`).

    Only success paths call this; a failed candidate stays preserved at
    ``candidates/<unit>``. Any stale pool is discarded first, so the pool holds at
    most one worktree, and the ``candidates/`` dir is removed once empty. When the
    move fails (git refuses a locked worktree or one holding submodules) the
    candidate is discarded as before and ``on_degraded`` (if given) is handed one
    line. Never raises on its own; ``on_degraded``'s faults propagate."""
    try:
        pool = candidate_pool_path(run_dir)
        if os.path.lexists(pool):
            discard_candidate_pool(repo_root, run_dir)
        candidate_pool_dir(run_dir).mkdir(parents=True, exist_ok=True)
        verify.worktree_move(repo_root, path, pool)
    except (verify.GitError, OSError, RuntimeError, ValueError) as e:
        discard_candidate_worktree(repo_root, path, run_dir)
        discard_candidate_pool(repo_root, run_dir)
        if on_degraded is not None:
            on_degraded(
                f"cannot park the integration candidate {path} for reuse ({e}); "
                "it was discarded and the next compose checks the target out afresh"
            )
        return
    try:
        candidate_worktrees_dir(run_dir).rmdir()
    except OSError:
        pass  # not empty (another preserved candidate) or already gone


def discard_candidate_pool(repo_root: Path, run_dir: Path) -> None:
    """Best-effort teardown of the run's parked candidate; never raises.

    The rmtree fallback is confined to this run's ``candidate-pool/`` dir, and that
    dir is removed once empty."""
    pool = candidate_pool_path(run_dir)
    if os.path.lexists(pool):
        try:
            verify.worktree_remove(repo_root, pool, force=True)
        except verify.GitError:
            _rmtree_confined(pool, run_dir, root=candidate_pool_dir(run_dir))
    verify.worktree_prune(repo_root)  # never raises
    try:
        candidate_pool_dir(run_dir).rmdir()
    except OSError:
        pass  # not empty or already gone


def discard_candidate_worktree(repo_root: Path, path: Path, run_dir: Path) -> None:
    """Best-effort teardown of an integration candidate; never raises.

    The rmtree fallback is confined to this run's ``candidates/`` dir, and the
    parent is removed once empty so a clean run leaves no scaffolding."""
    try:
        verify.worktree_remove(repo_root, path, force=True)
    except verify.GitError:
        _rmtree_confined(path, run_dir, root=candidate_worktrees_dir(run_dir))
    verify.worktree_prune(repo_root)  # never raises
    try:
        candidate_worktrees_dir(run_dir).rmdir()
    except OSError:
        pass  # not empty (another preserved candidate) or already gone


def discard_worktree(
    repo_root: Path,
    worktree_path: str,
    branch: str,
    *,
    run_dir: Path,
    root: Path | None = None,
    on_teardown_degraded: Callable[[str], None] | None = None,
) -> None:
    """Best-effort force teardown of a worktree + branch by path/name, for
    resume-restart of a crashed/interrupted unit. Tolerant of partial state.
    `worktree_path` arrives from persisted task state, so the rmtree fallback is
    confined to `run_dir`'s worktrees dir, or to ``root`` when given (a lending
    worker run's, see close_unit_workspace; _rmtree_confined).

    on_teardown_degraded, when given, is handed one line per worktree-private
    submodule clone the forced removal is about to destroy
    (private_submodule_clone_degrades) before it runs; the teardown itself is
    unchanged and stays silent on its own fallbacks."""
    if worktree_path:
        wt = Path(worktree_path)
        try:
            if wt.exists():
                if on_teardown_degraded is not None:
                    for line in private_submodule_clone_degrades(repo_root, wt):
                        on_teardown_degraded(line)
                verify.worktree_remove(repo_root, wt, force=True)
        except verify.GitError:
            # same gh-139 hazard as close_unit_workspace: a stray process (or a
            # dropped admin entry) can keep `git worktree remove` from clearing
            # the dir. A leftover dir breaks the resume re-mount at this same path
            # (`git worktree add` refuses a non-empty target), so drop to rmtree.
            _rmtree_confined(wt, run_dir, root=root)
        # prune git's admin entry regardless (harmless when nothing is stale) so a
        # half-removed worktree can't block that re-mount.
        verify.worktree_prune(repo_root)
    if branch:
        try:
            if verify.branch_exists(repo_root, branch):
                verify.delete_branch(repo_root, branch, force=True)
        except verify.GitError:
            pass
