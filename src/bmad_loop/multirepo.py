"""Sibling-repository workspaces (``[workspace]`` in policy.toml).

A workspace is a parent folder outside Git holding one BMAD documents repository
and one or more code repositories beside it. The engine keeps driving the
documents checkout exactly as it drives a single project, always from a unit
worktree, so an item's status stays private until its code has landed. This
module owns the other half: which code repositories an item targets, the
checkouts its sessions edit, and one Git record per repository
(``StoryTask.code_repos``).

A record is a flat string mapping, persisted in ``state.json``:

* ``repo`` / ``common``: the configured checkout and its Git common dir;
* ``active`` / ``branch``: where sessions work. A worktree under
  ``<run dir>/code/<item>/`` in worktree mode, ``repo`` itself in place;
* ``base`` / ``target``: the commit the item started from and the branch it
  lands on;
* ``ready``: the checkout was mounted (a missing one is then a fault);
* ``commit``: the item's verified result, ``base`` when nothing changed;
* ``tip``: in place, where the last session left the checkout. What stands there later
  is the operator's;
* ``intent``: the exact revision about to land, saved once its checks passed and
  BEFORE the target moves, so a crash on either side of the merge is told apart
  from Git history alone;
* ``landed``: the target revision that holds the item;
* ``closed``: a deferral dealt with this checkout.

Separate repositories cannot merge atomically. `compose` therefore merges and
checks every pending repository on the side, the documents are composed next, and
only then does `land` move the targets, one at a time and never back: a failure
pauses the run and a resume continues with the repositories that are still pending.
Both run only inside ``WorktreeFlow.integration_guard``, which holds every involved
repository's lock.
"""

from __future__ import annotations

import hashlib
import json
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from . import sprintstatus, ticketlayout, verify, worksource
from .platform_util import resolve_or_lexical, retrying_rmtree, safe_ref_segment, safe_segment
from .policy import load_workspace

if TYPE_CHECKING:
    from .bmadconfig import ProjectPaths
    from .journal import Journal
    from .model import StoryTask
    from .policy import Policy, WorkspacePolicy
    from .worktree_flow import WorktreeFlow

Record = dict[str, str]
Records = dict[str, Record]
# Copies the gitignored inputs a checkout needs: (source repo, new checkout).
Seeder = Callable[[Path, Path], None]
# An epic's slug to its breakdown file and that file's ``[[entry]]`` rows.
EpicReader = Callable[[str], tuple[Path, list[Any]]]

STORY_REPOS_FILE = "story-repos.yaml"
CODE_DIRNAME = "code"
CANDIDATES_DIRNAME = "code-candidates"
# Same bound, and reason, as recovery_flow.PRESERVE_REF_PROBE_LIMIT: a free ref
# name is looked for, never assumed, but not without end.
_PARK_REF_PROBES = 100
_SETTLE_PROBES = 5
_SETTLE_DELAY_S = 1.0


class WorkspaceError(verify.GitError):
    """An unsafe mapping, an unavailable checkout or an incomplete integration."""


def workspace_root(run_dir: Path) -> Path:
    """The parent folder owning ``.bmad-loop/runs/<run id>``."""
    return run_dir.parents[2]


# ------------------------------------------------------------ configuration


def documents_root(project: Path, cfg: WorkspacePolicy | None = None) -> Path:
    """The BMAD project for the folder a command was pointed at: the documents
    repository when that folder is a workspace, else the folder itself. Reads the
    policy alone, judges nothing and never raises, so a poller can call it: a folder
    the host cannot resolve is `load_paths`' fault to report. ``cfg`` answers for a
    policy that is not saved yet."""
    cfg = cfg or load_workspace(project / ".bmad-loop" / "policy.toml")
    return resolve_or_lexical(project / cfg.bmad) if cfg.enabled else project


def roots(parent: Path, cfg: WorkspacePolicy) -> tuple[Path, dict[str, Path]]:
    """The BMAD checkout and the code checkouts by name, each proven to be a
    distinct Git repository directly under ``parent``. Errors name the setting."""
    parent = parent.resolve()
    seen: dict[Path, str] = {}

    def checkout(setting: str, raw: str) -> Path:
        try:
            path = (parent / raw).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkspaceError(f"{setting} = {raw!r}: cannot resolve checkout: {exc}") from exc
        if Path(raw).is_absolute() or path.parent != parent or path.name == ".bmad-loop":
            raise WorkspaceError(
                f"{setting} = {raw!r}: expected a Git repository directly under {parent}"
            )
        if not path.is_dir() or not (path / ".git").exists():
            raise WorkspaceError(f"{setting} = {raw!r}: no Git checkout at {path}")
        common = verify.git_common_dir(path)
        if common in seen:
            raise WorkspaceError(
                f"{setting} = {raw!r}: duplicate of the repository {seen[common]} names"
            )
        seen[common] = setting
        return path

    docs = checkout("workspace.bmad", cfg.bmad)
    return docs, {name: checkout(f"workspace.repos.{name}", raw) for name, raw in cfg.repos}


def targets(cfg: WorkspacePolicy, raw: object, location: str) -> tuple[str, ...]:
    """Validate one item's ``repos`` value. Missing metadata selects a sole
    configured repository and is refused otherwise; nothing is ever guessed."""
    names = dict(cfg.repos)
    if raw is None and len(names) == 1:
        return tuple(names)
    if (
        not isinstance(raw, list)
        or not raw
        or any(not isinstance(name, str) or name not in names for name in raw)
        or len(set(raw)) != len(raw)
    ):
        raise WorkspaceError(
            f"{location}: set repos to a nonempty list of distinct names from {sorted(names)}"
        )
    return tuple(sorted(raw))


def _read_epic(paths: ProjectPaths, epic: str) -> tuple[Path, list[Any]]:
    if not paths.initiative_folder:
        raise WorkspaceError(f"{epic}: no active initiative")
    folder = ticketlayout.epic_folder(paths.initiative_folder, epic)
    path = ticketlayout.breakdown_dir(folder) / "tickets.toml"
    return path, tomllib.loads(path.read_text(encoding="utf-8")).get("entry", [])


def _ticket_id(value: object) -> str:
    """A ticket id as ``tickets.py`` compares it, where digits alone are a number: the
    ``06`` someone wrote is the ``6`` every view of the tree returns."""
    text = str(value).strip()
    return str(int(text)) if text.isdecimal() else text


def epic_reader(paths: ProjectPaths) -> EpicReader:
    """A reader that parses each epic's breakdown once, for a caller that asks about
    many of its tickets and wants one answer for all of them."""
    seen: dict[str, tuple[Path, list[Any]]] = {}

    def read(epic: str) -> tuple[Path, list[Any]]:
        if epic not in seen:
            seen[epic] = _read_epic(paths, epic)
        return seen[epic]

    return read


def resolve_item(
    paths: ProjectPaths,
    cfg: WorkspacePolicy,
    key: str,
    spec_folder: str = "",
    epic: str = "",
    entry_id: str = "",
    *,
    read_epic: EpicReader | None = None,
) -> tuple[str, ...]:
    """The code repositories an item targets, read from its BMAD metadata: the
    ticket's ``[[entry]]`` (``epic``), its ``stories.yaml`` entry
    (``spec_folder``), or its key in ``story-repos.yaml`` beside the board."""
    entries: Any
    try:
        if epic:
            path, entries = read_epic(epic) if read_epic else _read_epic(paths, epic)
        elif spec_folder:
            path = paths.project / spec_folder / "stories.yaml"
            entries = yaml.safe_load(path.read_text(encoding="utf-8"))
        else:
            path = paths.sprint_status.with_name(STORY_REPOS_FILE)
            board: Any = (
                yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
            ) or {}
            if not isinstance(board, dict):
                raise WorkspaceError(f"{path}: expected a mapping of story key to repo names")
            return targets(cfg, board.get(key), f"{path} ({key})")
        same = _ticket_id if epic else lambda value: str(value).strip()
        matches = [row for row in entries if same(row.get("id")) == same(entry_id or key)]
        if len(matches) != 1:
            raise WorkspaceError(f"{path}: expected one entry for {key}, found {len(matches)}")
        return targets(cfg, matches[0].get("repos"), f"{path} ({key})")
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
        raise WorkspaceError(f"cannot read the repo assignment of {key}: {exc}") from exc


def unmapped_items(
    paths: ProjectPaths, cfg: WorkspacePolicy, source: str, spec_folder: str = ""
) -> list[str]:
    """Why each unfinished item cannot be routed, for ``validate``; an item is named
    once and a finished one never. Tickets are read from their breakdown files,
    which hold no status, so a finished ticket without ``repos`` is listed too."""
    items: list[tuple[str, str, str]] = []  # key, epic, entry id
    if source == worksource.SOURCE_TICKETS:
        folder = paths.initiative_folder
        if folder is None:
            return []
        for path in sorted(ticketlayout.breakdown_dir(folder).glob("*/**/tickets.toml")):
            epic = path.relative_to(ticketlayout.breakdown_dir(folder)).parts[0]
            rows = tomllib.loads(path.read_text(encoding="utf-8")).get("entry", [])
            items += [(f"{epic}/{row.get('id')}", epic, str(row.get("id"))) for row in rows]
    elif source == worksource.SOURCE_STORIES:
        if not spec_folder:
            return []
        manifest = paths.project / spec_folder / "stories.yaml"
        try:
            entries = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            items = [(str(row.get("id")).strip(), "", "") for row in entries or []]
        except (yaml.YAMLError, TypeError, AttributeError) as exc:
            raise WorkspaceError(f"{manifest} is not a list of stories: {exc}") from exc
    else:
        board = sprintstatus.load(paths.sprint_status)
        items = [(story.key, "", "") for story in board.stories if story.status != "done"]
    problems: list[str] = []
    for key, epic, entry_id in items:
        try:
            resolve_item(paths, cfg, key, spec_folder if not epic else "", epic, entry_id)
        except WorkspaceError as exc:
            problems.append(str(exc))
    return problems


# ---------------------------------------------------------------- checkouts


def prepare(
    parent: Path,
    run_dir: Path,
    policy: Policy,
    task: StoryTask,
    names: tuple[str, ...],
    save: Callable[[], None],
    seed: Seeder,
) -> None:
    """Record and mount the checkouts ``task`` works in. Idempotent: a recorded
    checkout is re-validated, never re-cut, so a resume keeps its commits."""
    _, repos = roots(parent, policy.workspace)
    if task.code_repos and set(task.code_repos) != set(names):
        raise WorkspaceError(
            f"{task.story_key}: its repos changed from {sorted(task.code_repos)} to "
            f"{sorted(names)} after it started; restore the assignment, then resume"
        )
    isolated = policy.scm.isolation == "worktree"
    base_dir = run_dir / CODE_DIRNAME / safe_segment(task.story_key)
    token = hashlib.sha256(
        f"{run_dir.name}:{task.story_key}:{task.generation}".encode()
    ).hexdigest()[:20]
    # Every repository is checked before the first one is touched.
    for name in names:
        repo = repos[name]
        active = base_dir / repo.name if isolated else repo
        saved = task.code_repos.get(name)
        if saved is not None:
            if saved["repo"] != str(repo) or saved["active"] != str(active):
                raise WorkspaceError(
                    f"{name}: configured checkout changed after {task.story_key} started "
                    f"(was {saved['repo']}, now {repo})"
                )
            continue
        if not verify.worktree_clean(repo) or verify.merge_in_progress(repo):
            raise WorkspaceError(f"{name}: {repo} has uncommitted changes; commit or stash them")
        target = verify.current_branch(repo)
        if not target or target == "HEAD":
            raise WorkspaceError(f"{name}: {repo} has no branch checked out to land on")
    for name in names:
        repo = repos[name]
        saved = task.code_repos.get(name)
        if saved is None:
            target = verify.current_branch(repo)
            saved = {
                "repo": str(repo),
                "active": str(base_dir / repo.name if isolated else repo),
                "base": verify.rev_parse_head(repo),
                "target": target,
                "common": str(verify.git_common_dir(repo)),
                "branch": f"bmad-loop/{token}/{name}" if isolated else target,
            }
            task.code_repos[name] = saved
            save()
        active = Path(saved["active"])
        if not active.exists():
            if saved.get("ready"):
                raise WorkspaceError(f"{name}: its worktree is missing at {active}")
            active.parent.mkdir(parents=True, exist_ok=True)
            verify.worktree_add(repo, active, saved["branch"], saved["base"])
        check_mount(saved)
        if not saved.get("ready"):
            if isolated:
                seed(repo, active)
            saved["ready"] = "yes"
            save()


def _in_place(record: Record) -> bool:
    return record["active"] == record["repo"]


def check_mount(record: Record) -> None:
    active = Path(record["active"])
    if (
        verify.git_common_dir(active) != Path(record["common"])
        or verify.current_branch(active) != record["branch"]
        or not verify.is_ancestor(active, record["base"], verify.rev_parse_head(active))
    ):
        raise WorkspaceError(
            f"{active} is not on branch {record['branch']} above {record['base'][:12]}"
        )


def validate_records(parent: Path, policy: Policy, task: StoryTask) -> None:
    """Refuse persisted checkouts the current configuration no longer names."""
    _, repos = roots(parent, policy.workspace)
    runs_dir = (parent / ".bmad-loop" / "runs").resolve()
    for name, record in task.code_repos.items():
        repo = repos.get(name)
        if (
            repo is None
            or str(repo) != record["repo"]
            or str(verify.git_common_dir(repo)) != record["common"]
        ):
            raise WorkspaceError(f"{name}: workspace.repos no longer names {record['repo']}")
        if record.get("landed"):
            continue  # its checkout has served its purpose, and may be gone already
        active = Path(record["active"])
        if policy.scm.isolation == "none":
            if active != repo:
                raise WorkspaceError(f"{name}: started in a worktree, but isolation is now none")
        elif (
            not active.resolve().is_relative_to(runs_dir)
            or active.name != repo.name
            or not verify.worktree_is_registered(repo, active)
        ):
            raise WorkspaceError(f"{name}: {active} is not a worktree this workspace created")
        check_mount(record)


def patches(records: Records) -> dict[str, str]:
    """Each checkout's full change since its own base, untracked files included."""
    result: dict[str, str] = {}
    for name, record in records.items():
        check_mount(record)
        result[name] = verify.capture_diff(Path(record["active"]), record["base"])
    return result


# ----------------------------------------------------------------- sessions


def application_context(cfg: WorkspacePolicy, targets: Iterable[str] | None = None) -> str:
    """Describe the applications touched by an item, or the whole layout for validation."""
    selected = set(targets) if targets is not None else None
    apps = [app for app in cfg.apps if selected is None or selected.intersection(app.repos)]
    if not apps:
        return ""
    groups = []
    for app in apps:
        roles = ", ".join(f"{role}={'+'.join(names)}" for role, names in app.roles)
        groups.append(f"{app.name} ({roles})")
    members = {name for app in apps for name in app.repos}
    shared = [name for name in cfg.shared_repos if name in members]
    if shared:
        groups.append("shared repositories: " + ", ".join(shared))
    return "Applications: " + "; ".join(groups)


def session_context(task: StoryTask, run_dir: Path, cfg: WorkspacePolicy) -> str:
    """The prompt suffix that points a session at its code checkouts.

    Worded against the pinned ``bmad-build-auto`` contract: steps 3 and 4 stage one
    ``{diff_file}`` from the plan's single ``baseline_revision`` and every review
    lens reads that file, so a session launched among the documents would review a
    docs-only diff unless told what else belongs in it."""
    folder = run_dir / "repo-context" / safe_segment(task.story_key)
    folder.mkdir(parents=True, exist_ok=True)
    diff = folder / "changes.diff"
    diff.write_text(
        "".join(
            f"\n### Repo {name} at {task.code_repos[name]['active']}\n{patch}"
            for name, patch in patches(task.code_repos).items()
        ),
        encoding="utf-8",
    )
    checkouts = {
        name: {"checkout": record["active"], "baseline": record["base"]}
        for name, record in task.code_repos.items()
    }
    context = application_context(cfg, task.code_repos)
    if context:
        context = (
            f"\n{context}. These roles are context only. Edit only the assigned checkouts above."
        )
    return (
        "\nWorkspace instructions: this directory holds the BMAD documents only. The code for "
        f"this item lives in these separate Git checkouts: {json.dumps(checkouts)}. Make every "
        "code change and run every check there, and follow the agent instruction files in each "
        "one. Do not edit any other checkout, and do not merge, push or switch branches: "
        "bmad-loop integrates the result. Keep the plan's baseline_revision as the documents' "
        "own commit; it does not cover the code. Whenever the skill stages {diff_file}, write "
        "the change of every checkout above since its own baseline into it, untracked files "
        "included, under one '### Repo <name>' heading each. The combined diff as this session "
        f"starts is {diff}. Subagents do not see this message: repeat the checkout list and "
        "baselines in every subagent prompt, the implementer's and each review lens's included."
        f"{context}"
    )


def _bystanders(parent: Path, policy: Policy, task: StoryTask) -> list[Path]:
    """The configured code checkouts this item's sessions must leave alone: the
    unselected ones, and in worktree mode the selected ones' own checkouts."""
    _, repos = roots(parent, policy.workspace)
    active = {record["active"] for record in task.code_repos.values()}
    return [repo for repo in repos.values() if str(repo) not in active]


def _settled_clean(repo: Path) -> bool:
    """Whether ``repo`` is clean, given time to finish a merge: another ticket landing
    there writes files before Git records them, which reads as dirt for a moment."""
    for _ in range(_SETTLE_PROBES - 1):
        if verify.worktree_clean(repo):
            return True
        time.sleep(_SETTLE_DELAY_S)
    return verify.worktree_clean(repo)


@dataclass(frozen=True)
class Bystander:
    """A checkout a session must not touch, as it was before that session."""

    seen: verify.TreeFingerprint
    clean: bool


def _fingerprint(repo: Path) -> verify.TreeFingerprint:
    try:
        return verify.worktree_fingerprint(repo)
    except verify.FingerprintRefused as exc:
        raise WorkspaceError(
            f"{repo} holds a submodule folder that cannot be watched for changes ({exc}). "
            "Initialize that submodule, or leave its folder there and empty"
        ) from exc


def observe_bystanders(parent: Path, policy: Policy, task: StoryTask) -> dict[Path, Bystander]:
    """What the checkouts a session must not touch look like before it starts."""
    before: dict[Path, Bystander] = {}
    for repo in _bystanders(parent, policy, task):
        clean = _settled_clean(repo) if policy.scm.max_parallel > 1 else verify.worktree_clean(repo)
        before[repo] = Bystander(_fingerprint(repo), clean)
    return before


def checkpoint_bystanders(task: StoryTask, before: dict[Path, Bystander]) -> None:
    task.pending_bystanders = {str(repo): asdict(was) for repo, was in before.items()}


def pending_bystanders(parent: Path, policy: Policy, task: StoryTask) -> dict[Path, Bystander]:
    """Read only configured checkouts, never paths supplied by the saved state."""
    repos = _bystanders(parent, policy, task)
    if set(map(str, repos)) != set(task.pending_bystanders):
        raise WorkspaceError("the set of checkouts to compare changed after the session")
    before = {}
    for repo in repos:
        saved = task.pending_bystanders[str(repo)]
        seen = saved["seen"]
        fingerprint = verify.TreeFingerprint(
            seen["head"], seen["tree"], tuple(tuple(row) for row in seen["submodules"])
        )
        before[repo] = Bystander(fingerprint, saved["clean"])
    return before


def changed_bystanders(
    before: dict[Path, Bystander], policy: Policy, landings: Callable[[], set[str]]
) -> list[Path]:
    """The checkouts whose commit or content moved. In a parallel run another ticket
    may land there meanwhile: a checkout that was clean, is clean again and moved
    forward to one of ``landings`` (the revisions the coordinator recorded) is
    accounted for. Those include older landings, which only a rewind goes back to."""

    def landed(repo: Path, was: Bystander) -> bool:
        if policy.scm.max_parallel <= 1 or not was.clean or not _settled_clean(repo):
            return False
        now = verify.rev_parse_head(repo)
        return now in landings() and verify.is_ancestor(repo, was.seen.head, now)

    return [
        repo
        for repo, was in before.items()
        if _fingerprint(repo) != was.seen and not landed(repo, was)
    ]


# ------------------------------------------------------------- verification


def _checks(policy: Policy, names: Iterable[str]) -> tuple[dict[str, tuple[str, ...]], Any]:
    """The commands an item targeting ``names`` runs: each repository's own, and the
    integration entries whose repositories are all among them."""
    present = set(names)
    extra = dict(policy.workspace.verify)
    own = {name: (*policy.verify.commands, *extra.get(name, ())) for name in names}
    return own, [entry for entry in policy.workspace.integration if present.issuperset(entry[0])]


def effective_commands(policy: Policy, names: Iterable[str]) -> tuple[str, ...]:
    """Every command :func:`commands` could run for ``names``, for a caller that only
    asks whether there is one."""
    own, integration = _checks(policy, list(names))
    return (*(c for checks in own.values() for c in checks), *(c for _, c in integration))


def commands(policy: Policy, records: Records) -> list[verify.CommandResult]:
    """Run the shared and per-repo checks in every checkout, then each integration
    check whose repositories are all present, from the folder holding them. Each
    result names the repositories it ran for and the directory it ran in."""
    own, integration = _checks(policy, list(records))
    results: list[verify.CommandResult] = []

    def run(label: str, cwd: Path, checks: tuple[str, ...]) -> bool:
        local = replace(policy, verify=replace(policy.verify, commands=checks))
        batch = verify.run_verify_commands(local, cwd)
        results.extend(replace(item, label=label, cwd=cwd) for item in batch)
        return not any(item.interrupted for item in batch)

    for name, checks in own.items():
        if checks and not run(name, Path(records[name]["active"]), checks):
            return results
    if any(item.returncode != 0 for item in results):
        return results
    for names, command in integration:
        folder = Path(records[names[0]]["active"]).parent
        if not run("+".join(names), folder, (command,)):
            break
    return results


# ------------------------------------------------------- rejected attempts


def _park(record: Record, run_id: str, attempt: int) -> str | None:
    """Park everything above ``base`` (commits and uncommitted work) on a recovery
    ref in the code repository; None when there is nothing to lose. A checkout that is
    already gone, removed by hand or by a teardown cut short, leaves its branch, whose
    commits are parked unless the attempt's own ref holds them."""
    repo, active = Path(record["repo"]), Path(record["active"])
    mounted = active.exists()
    if mounted:
        head = verify.rev_parse_head(active)
    elif verify.branch_exists(repo, record["branch"]):
        head = verify.ref_revision(repo, f"refs/heads/{record['branch']}")
    else:
        return None
    dirty = mounted and not verify.worktree_clean(active)
    if head == record["base"] and not dirty:
        return None
    stem = f"refs/attempt-preserve-dirty/{safe_ref_segment(run_id)}-{record['base'][:8]}-{attempt}"
    ref = stem
    for serial in range(2, _PARK_REF_PROBES + 2):
        if not verify.ref_exists(repo, ref):
            break
        if not dirty and verify.is_ancestor(repo, head, ref):
            return ref
        ref = f"{stem}-r{serial}"
    else:
        raise verify.PreserveRefExhaustedError(f"no free recovery ref for {stem} in {repo}")
    if not dirty or verify.snapshot_worktree(active, ref, baseline_untracked=[]) is None:
        verify.create_ref(repo, ref, head)
    return ref


def rewind(
    policy: Policy, task: StoryTask, run_id: str, journal: Journal, *, forced: bool = False
) -> None:
    """Take every code checkout back to its base after a rejected attempt, parking
    the attempt first. The operator's own checkouts (in-place mode) follow
    ``scm.rollback_on_failure`` unless ``forced`` by a human-initiated re-drive."""
    pending: list[tuple[str, Record]] = []
    for name, record in task.code_repos.items():
        check_mount(record)
        active = Path(record["active"])
        if verify.rev_parse_head(active) != record["base"] or not verify.worktree_clean(active):
            pending.append((name, record))
    blocked = [r for _, r in pending if _in_place(r)]
    if blocked and not (forced or policy.scm.rollback_on_failure):
        steps = "; ".join(f"`git -C {r['repo']} reset --hard {r['base'][:12]}`" for r in blocked)
        raise WorkspaceError(
            f"{task.story_key}: the rejected attempt is still in your own checkout and "
            "[scm] rollback_on_failure is off. Save anything you want to keep, then go back to "
            f"the starting commit ({steps}, and remove leftover untracked files)"
        )
    for name, record in pending:
        active = Path(record["active"])
        ref = _park(record, run_id, task.attempt)
        verify.safe_rollback(active, record["base"], baseline_untracked=[])
        record.pop("commit", None)
        journal.append(
            "workspace-attempt-parked", story_key=task.story_key, repo=name, snapshot_ref=ref or ""
        )


def _remove_worktree(repo: Path, path: Path, task: StoryTask, journal: Journal) -> None:
    """``git worktree remove --force``, journaling first each submodule clone that
    lives in the worktree's own admin dir and goes with it, as every unit teardown
    does (`workspace.private_submodule_clone_degrades`)."""
    # lazy: -> runs -> here
    from .workspace import private_submodule_clone_records, stranded_submodule_clone_records

    if path.exists():
        lost = private_submodule_clone_records(repo, path)
    else:
        lost = stranded_submodule_clone_records(repo, checkout=path)
    for _, line in lost:
        journal.append("worktree-teardown-degraded", story_key=task.story_key, error=line)
    verify.worktree_remove(repo, path, force=True)


def _unmount(repo: Path, path: Path, task: StoryTask, journal: Journal) -> None:
    """Remove the worktree at ``path``: its folder, and Git's entry for it. Either may
    be gone already. Git keeps the entry of a folder deleted by hand, and until that
    goes too it neither deletes the branch nor mounts anything there again."""
    if path.exists() and not verify.worktree_is_registered(repo, path):
        retrying_rmtree(path)
    if any(listed.resolve() == path.resolve() for listed in verify.worktree_list(repo)):
        _remove_worktree(repo, path, task, journal)


def _release(name: str, record: Record, task: StoryTask, run_id: str, journal: Journal) -> None:
    """Park what a code worktree holds, then remove it and its branch. Each step finds
    what an earlier, interrupted call left."""
    if ref := _park(record, run_id, task.attempt):
        journal.append(
            "workspace-attempt-parked", story_key=task.story_key, repo=name, snapshot_ref=ref
        )
    repo = Path(record["repo"])
    _unmount(repo, Path(record["active"]), task, journal)
    if verify.branch_exists(repo, record["branch"]):
        verify.delete_branch(repo, record["branch"], force=True)


def note_tips(task: StoryTask, journal: Journal) -> None:
    """Record where a session left the operator's own checkouts (in-place mode), so a
    re-drive can tell the attempt's commits from the operator's. An unread one has no
    tip, and a re-drive then parks whatever is there."""
    for name, record in task.code_repos.items():
        if not _in_place(record):
            continue
        record.pop("tip", None)
        try:
            record["tip"] = verify.rev_parse_head(Path(record["repo"]))
        except (OSError, verify.GitError) as exc:
            journal.append(
                "workspace-tip-unread", story_key=task.story_key, repo=name, reason=str(exc)
            )


def _keep_fixes(name: str, record: Record) -> None:
    """Start a re-drive from what the operator committed in place once the attempt had
    stopped, as a single project's re-arm does. Everything else there is the attempt."""
    repo, base = Path(record["repo"]), record["base"]
    tip = record.get("commit") or record.get("tip")  # the loop's own commit is the attempt's
    head = verify.rev_parse_head(repo)
    if tip is None or head in (tip, base) or not verify.is_ancestor(repo, base, head):
        return
    # A partial reset can leave an earlier rejected commit under the fix even
    # when the rejected tip itself is no longer reachable.
    if tip != base and not set(verify.commits_above(repo, base, tip)).isdisjoint(
        verify.commits_above(repo, base, head)
    ):
        raise WorkspaceError(
            f"{name}: your commits in {repo} stand on top of the rejected attempt's own, so "
            "one cannot be kept without the other. With nothing uncommitted there, move "
            f"yours off it (`git -C {repo} rebase --onto {base[:12]} {tip[:12]}`)"
        )
    # A sibling can pause this restart before rewind. A retry must judge any
    # further fixes against the accepted baseline, even after a loop commit.
    record["base"] = record["tip"] = head
    record.pop("commit", None)


def restart(
    policy: Policy, task: StoryTask, run_id: str, journal: Journal, save: Callable[[], None]
) -> None:
    """Release every checkout so the item starts over from the current targets."""
    if any(record.get("landed") for record in task.code_repos.values()):
        raise WorkspaceError(
            f"{task.story_key}: part of its code has already landed, so it cannot start over"
        )
    mounted = {n: r for n, r in task.code_repos.items() if not _in_place(r)}
    if len(mounted) != len(task.code_repos):
        redrive = task.rearmed or task.resolved_redrive
        if redrive:
            for name, record in task.code_repos.items():
                _keep_fixes(name, record)
        rewind(policy, task, run_id, journal, forced=redrive)
    for name, record in mounted.items():
        _release(name, record, task, run_id, journal)
    task.code_repos = {}
    save()


def unclosed(task: StoryTask) -> bool:
    """Whether a deferral was cut short before every checkout was closed."""
    return any(not record.get("closed") for record in task.code_repos.values())


def discard(flow: WorktreeFlow, task: StoryTask) -> None:
    """Close a deferred item's checkouts the way ``integrate_unit`` closes its
    documents mount: a patch per repo, then keep or drop per ``keep_failed``.

    Each is marked ``closed`` and saved, so a resume after a fault finishes the rest.
    The mark is what tells: a checkout kept on purpose is still there afterwards."""
    folder = flow.run_dir / "failed" / safe_segment(task.story_key)
    for name, record in task.code_repos.items():
        active = Path(record["active"])
        if record.get("closed"):
            continue
        if active.exists():
            patch = verify.capture_diff(
                active, record["base"], max_file_bytes=flow.failed_diff_max_bytes()
            )
            if patch:
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{name}.patch").write_text(patch, encoding="utf-8")
        if _in_place(record):
            continue  # closed below, once the operator's checkout is rewound
        kept = flow.policy.scm.keep_failed
        if not kept:
            _release(name, record, task, flow.state.run_id, flow.journal)
        record["closed"] = "yes"
        flow._save()
        flow.journal.append(
            "workspace-closed", story_key=task.story_key, repo=name, path=str(active), kept=kept
        )
    if unclosed(task):
        rewind(flow.policy, task, flow.state.run_id, flow.journal)
        for record in task.code_repos.values():
            record["closed"] = "yes"
        flow._save()


# -------------------------------------------------------------- integration


def finalize(
    parent: Path,
    policy: Policy,
    task: StoryTask,
    message: str,
    save: Callable[[], None],
    journal: Journal,
) -> None:
    """Collapse each changed checkout into one commit on its base.

    Saved per repository. A crash between a commit and its save squashes again on
    resume, onto the same base and with the same tree, so no commit is doubled."""
    validate_records(parent, policy, task)
    changes = patches(task.code_repos)
    # A park may owe nothing but the operator's actions, so it may change no code.
    if not any(changes.values()) and not (task.operator_actions or task.ticket_park_pending):
        raise WorkspaceError(f"{task.story_key}: no code changed in {', '.join(changes)}")
    for name, record in task.code_repos.items():
        active = Path(record["active"])
        if record.get("commit"):
            if verify.rev_parse_head(active) != record["commit"] or not verify.worktree_clean(
                active
            ):
                raise WorkspaceError(f"{name}: {active} changed after its commit was recorded")
            continue
        head: str | None = record["base"]
        if changes[name]:
            head = verify.finalize_commit(active, record["base"], message)
            if not head:
                raise WorkspaceError(f"{name}: its changes in {active} produced no commit")
        record["commit"] = head
        save()
        journal.append(
            "workspace-commit",
            story_key=task.story_key,
            repo=name,
            commit=head,
            changed=bool(changes[name]),
        )


def committed(task: StoryTask) -> bool:
    """Whether every code repository holds the item's verified commit. From here on
    nothing is left to re-drive: whatever fails is retried by a resume."""
    return bool(task.code_repos) and all(r.get("commit") for r in task.code_repos.values())


@dataclass(frozen=True)
class Landing:
    """A composed and checked merge of an item's code, ready for :func:`land`."""

    heads: dict[str, str]  # each target's head the merge was composed on
    pending: tuple[str, ...]  # the repositories still to land


def _require_target(name: str, record: Record) -> str:
    """The head of the target's checkout, proven to be on the target branch."""
    repo = Path(record["repo"])
    if (
        verify.current_branch(repo) != record["target"]
        or not verify.worktree_clean(repo)
        or verify.merge_in_progress(repo)
    ):
        raise WorkspaceError(
            f"{name}: {repo} must be clean, on {record['target']} and not mid-merge"
        )
    return verify.rev_parse_head(repo)


def _read_target(name: str, record: Record) -> str:
    """The target's head, with ``landed`` set when Git history already proves that
    this run put the item there, or that there was nothing to put."""
    repo = Path(record["repo"])
    head = _require_target(name, record)
    if landed := record.get("landed"):
        if not verify.is_ancestor(repo, landed, head):
            raise WorkspaceError(
                f"{name}: {record['target']} no longer contains the landed commit {landed[:12]}"
            )
        return head
    if verify.rev_parse_head(Path(record["active"])) != record["commit"]:
        raise WorkspaceError(f"{name}: {record['active']} moved after verification")
    intent = record.get("intent")
    if intent and verify.is_ancestor(repo, intent, head):
        record["landed"] = intent
    elif record["commit"] == record["base"] or _in_place(record):
        if not verify.is_ancestor(repo, record["commit"], head):
            raise WorkspaceError(f"{name}: {repo} no longer contains {record['commit'][:12]}")
        record["landed"] = record["commit"]
    return head


def _drop_candidates(flow: WorktreeFlow, task: StoryTask, folder: Path) -> None:
    for record in task.code_repos.values():
        repo = Path(record["repo"])
        _unmount(repo, folder / repo.name, task, flow.journal)
    if folder.exists():
        retrying_rmtree(folder)


def _require_unchanged(checked: Records, results: dict[str, str]) -> None:
    """Refuse a pass whose commands changed what they were checking: the composed
    commits are what lands, and what passed was something else. Files Git does not
    track are build output and land nowhere."""
    for name, record in checked.items():
        path = Path(record["active"])
        moved = verify.rev_parse_head(path) != results[name]
        edited = sorted(rel for rel, xy in verify.dirty_paths(path).items() if xy != "??")
        if moved or edited:
            what = ", ".join(edited) or "the commit they ran on"
            raise WorkspaceError(
                f"{name}: the checks passed but changed {what} in {path}, so what passed is "
                f"not what would land, and nothing more was merged. Commit that change on "
                f"{record['target']} if it belongs there, or stop the check from making it"
            )


def _candidate_folder(flow: WorktreeFlow, task: StoryTask) -> Path:
    return flow.run_dir / CANDIDATES_DIRNAME / safe_segment(task.story_key)


def compose(
    flow: WorktreeFlow,
    task: StoryTask,
    seed: Seeder,
    check: Callable[[Path, Records], verify.VerifyOutcome],
) -> Landing:
    """Merge every pending repository in a throwaway worktree and check the result.
    No target moves, so any refusal here leaves all of them as they were.

    An item's commit found on its target without this run having recorded it there
    was merged by hand. That merge is the operator's work and was never verified, so
    it counts as landed only once these checks have passed over it."""
    policy = flow.policy
    records = task.code_repos
    validate_records(workspace_root(flow.run_dir), policy, task)
    heads = {name: _read_target(name, record) for name, record in records.items()}
    flow._save()
    unlanded = [name for name, record in records.items() if not record.get("landed")]
    if not unlanded:
        return Landing(heads, ())
    by_hand = [
        name
        for name in unlanded
        if verify.is_ancestor(Path(records[name]["repo"]), records[name]["commit"], heads[name])
    ]
    pending = tuple(name for name in unlanded if name not in by_hand)
    folder = _candidate_folder(flow, task)
    _drop_candidates(flow, task, folder)
    composed: Records = {}
    results = dict(heads)

    def mount(name: str) -> Path:
        path = folder / Path(records[name]["repo"]).name
        folder.mkdir(parents=True, exist_ok=True)
        verify.worktree_add_detached(Path(records[name]["repo"]), path, heads[name])
        composed[name] = {**records[name], "active": str(path)}
        return path

    for name in pending:
        record = records[name]
        path = mount(name)
        try:
            verify.merge_branch(
                path,
                record["commit"],
                strategy=policy.scm.merge_strategy,
                message=f"Integrate {task.story_key} ({name})",
            )
        except verify.GitError as exc:
            raise WorkspaceError(
                f"{name}: {record['branch']} does not merge into {record['target']}, which "
                f"was not touched. Merge {record['branch']} into {record['target']} in "
                f"{record['repo']} yourself, then resume. {exc}"
            ) from exc
        results[name] = verify.rev_parse_head(path)
    # The rule a single project follows (`_verify_candidate_or_escalate`): the item's own
    # verification stands only while no target moved and every result holds the same
    # files, since a commit hook can rewrite a merge onto a target that never moved.
    stale = any(
        heads[name] != record.get("landed", record["base"])
        or verify.revision_tree_oid(Path(record["repo"]), results[name])
        != verify.revision_tree_oid(Path(record["repo"]), record["commit"])
        for name, record in records.items()
    )
    configured = policy.scm.verify_candidate
    if configured == "always" or (configured == "if-moved" and stale):
        for name in records:  # the checks see every repository side by side
            if name not in composed:
                mount(name)
        for record in composed.values():
            seed(Path(record["repo"]), Path(record["active"]))
        ordered = {name: composed[name] for name in records}
        outcome = check(folder, ordered)
        if not outcome.ok:
            raise WorkspaceError(
                f"the merged code failed its checks in {folder}, and nothing more was merged: "
                f"{outcome.reason}"
            )
        _require_unchanged(ordered, results)
    for name in pending:
        records[name]["intent"] = results[name]
    for name in by_hand:
        records[name]["landed"] = records[name]["commit"]
    flow._save()
    return Landing(heads, pending)


def land(flow: WorktreeFlow, task: StoryTask, landing: Landing) -> None:
    """Move each pending target onto its composed merge, one at a time."""
    for name in landing.pending:
        record = task.code_repos[name]
        repo = Path(record["repo"])
        if _require_target(name, record) != landing.heads[name]:
            raise WorkspaceError(f"{name}: {repo} moved while its merge was being checked")
        verify.merge_branch(repo, record["intent"], strategy="ff")
        # By name: git moves whatever is checked out, HEAD would vouch for any branch.
        if verify.ref_revision(repo, f"refs/heads/{record['target']}") != record["intent"]:
            raise WorkspaceError(
                f"{name}: the merge in {repo} did not reach {record['target']}; its checkout "
                "changed branch meanwhile"
            )
        record["landed"] = record["intent"]
        flow._save()
        flow.journal.append(
            "workspace-landed", story_key=task.story_key, repo=name, commit=record["landed"]
        )
    _drop_candidates(flow, task, _candidate_folder(flow, task))


def cleanup(flow: WorktreeFlow, task: StoryTask) -> None:
    """Retire a landed item's worktrees. Anything unexpected there is kept and
    journaled: the code is safe on its target, so this never stops a run."""
    for name, record in task.code_repos.items():
        active = Path(record["active"])
        if _in_place(record) or not record.get("landed") or not active.exists():
            continue
        try:
            check_mount(record)
            if verify.rev_parse_head(active) != record["commit"] or not verify.worktree_clean(
                active
            ):
                raise WorkspaceError(f"changed after it landed: {active}")
            _remove_worktree(Path(record["repo"]), active, task, flow.journal)
            if flow.policy.scm.delete_branch:
                verify.delete_branch(Path(record["repo"]), record["branch"], force=True)
        except (OSError, verify.GitError) as exc:
            flow.journal.append(
                "workspace-cleanup-warning",
                story_key=task.story_key,
                repo=name,
                reason=str(exc),
            )


def recorded_repos(tasks: Iterable[StoryTask]) -> list[Path]:
    """Every code repository a run's items recorded, for run-dir reclaim."""
    return sorted({Path(r["repo"]) for task in tasks for r in task.code_repos.values()})
