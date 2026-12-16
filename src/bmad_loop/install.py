"""`bmad-loop init`: make a target project orchestratable.

- registers the installed bmad-loop relay console script by absolute path
- idempotently merges hook registrations into each selected CLI's hook config
  (dialect + native->canonical event map come from the CLI profile)
- installs the bundled bmad-loop-* skills into each selected CLI's skill tree
  (.claude/skills for claude, .agents/skills for codex/gemini/copilot)
- writes .bmad-loop/policy.toml from the template (if missing)
- gitignores generated dirs: .bmad-loop/runs/ (per-run state) and
  .bmad-loop/cache/ (engine plugins' rebuildable caches, e.g. the Unity Library)

Every dialect registers the same installed relay under the CLI's native event
names while passing the canonical event name as an argument, so the
orchestrator's signal watcher is CLI-agnostic.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal, NamedTuple

from . import bmadconfig, childrun, skill_locate, ticketlayout, ticketmodel, ticketstore, tickettree
from .adapters.profile import (
    ALIASES,
    CANONICAL_EVENTS,
    CLIProfile,
    ProfileError,
    load_profiles,
    parse_cli_version,
)
from .checks import Finding
from .platform_util import atomic_write_bytes, atomic_write_text, file_lock
from .policy import POLICY_TEMPLATE
from .process_host import ProcessHostError, get_process_host
from .skill_locate import Located, SkillScope, as_scope
from .verify import (
    GitError,
    git_below_floor,
    git_bytes,
    git_floor_text,
    git_version_at_least,
)

# The probe-adapter capture hook participates in merge_hooks' dedup only (a
# probe re-merge must stay idempotent) and never counts as a relay
# registration. Probe capture has a separate command shape.
PROBE_MARKER = "bmad_loop_probe_hook"
GEMINI_HOOK_TIMEOUT_MS = 60_000
COPILOT_HOOK_TIMEOUT_SEC = 60
ANTIGRAVITY_HOOK_TIMEOUT_SEC = 60  # agy hook timeouts are seconds (default 30)
# agy's .agents/hooks.json keys by hook NAME at the top level (not a "hooks"
# wrapper); bmad-loop registers all its handlers under this single group.
ANTIGRAVITY_HOOK_GROUP = "bmad-loop"

# The bmad-loop-* skills bundled in the wheel (bmad_loop/data/skills/, mapped from
# the repo-root `skills/` at build time; see :func:`skills_root`) that
# `bmad-loop init` lays down. The inner dev primitive (`bmad-build-auto`, formerly
# `bmad-dev-auto`) is upstream (not bundled here): the orchestrator drives it as an
# already-installed skill. These dirs are the only skills init writes: the
# BMAD-installed skills and `_bmad/` are read, never modified. `bmod-bmad-loop` is
# the module record BMAD v7 `bmad setup` discovers (its `bmod.toml`); it is never
# invoked, so on v6 it is an inert skill folder.
MODULE_SKILLS = (
    "bmad-loop-resolve",
    "bmad-loop-sweep",
    "bmad-loop-setup",
    "bmod-bmad-loop",
)

# Which upstream install ships the skills the base-skill findings require, in both
# BMAD config eras (bmadconfig.ProjectPaths.era): v6 installs them with the bmm
# module, v7 with the method module (`_bmad/method`, the bmod-method record).
BMAD_FLOOR_TEXT = (
    "the bmm module (BMAD-METHOD >= 6.10.0) or, on BMAD v7, the method module (bmod-method >= 6.13)"
)
# Which upstream install ships the REVIEW skills a review finding names. They differ
# from the primitive's floor on v7: the merged `bmad-review` moved out of the method
# module into core-tools (the bmod-core-tools record lists it).
REVIEW_FLOOR_TEXT = (
    "the bmm module (BMAD-METHOD >= 6.10.0) or, on BMAD v7, the core-tools module "
    "(which ships bmad-review)"
)

# The inner dev primitive, in both upstream eras. BMAD-METHOD PR #2651 (shipped in
# bmad-method 6.10.1-next.33) renamed `bmad-dev-auto` -> `bmad-build-auto` and left a
# forwarding SHIM behind under the old name: a lone SKILL.md whose customization
# migration gate is INTERACTIVE, so an unattended session that dispatches to it can
# HALT having written nothing to disk — no spec, no result artifact, nothing the
# post-session verification can read. The orchestrator therefore never accepts the
# shim: it resolves the primitive on disk (:func:`resolve_dev_primitive`) and fails
# the preflight when only the shim is installed.
#
# The shim carries no step files and no customize.toml, so DEV_PRIMITIVE_MARKERS —
# which already pinned "a real, complete install" — doubles as the shim detector.
# Markers pin BOTH a step file (catches a truncated copy) AND customize.toml, the
# layer/handoff config step-04 resolves review_layers from (BMAD-METHOD
# #2535/#2550): a pre-July bmm install predating it would let every dev run's
# step-04 fail.
DEV_PRIMITIVE_NEW = "bmad-build-auto"
DEV_PRIMITIVE_LEGACY = "bmad-dev-auto"
DEV_PRIMITIVE_MARKERS = ("step-04-review.md", "customize.toml")

# The adapter roles whose skill tree is asked for the dev primitive and for the
# review layers that primitive invokes inline — i.e. every question this module's
# skill checks ask. Triage is deliberately absent: its only prompt is
# `/bmad-loop-sweep`, which is in MODULE_SKILLS and is laid into that tree by
# `bmad-loop init`, so a triage-only CLI never needs one byte of the bmm module.
# Gating it anyway makes `[adapter.triage] name = "gemini"` under a claude dev/review
# pair demand the whole module in `.agents/skills` — a hard preflight FAIL over a
# tree no session ever dispatches one of these skills into.
#
# This must stay the same set `WorktreeFlow.worktree_profiles` provisions, which
# reads this constant for exactly that reason. A tree gated here that no worktree
# carries refuses runs over a skill no session will ever read; a tree provisioned but
# not gated ships a session into the `Unknown command` stall the preflight exists to
# catch. Neither has a defensible reading, so the two move together or not at all.
DEV_PRIMITIVE_ROLES: tuple[str, ...] = ("dev", "review")

# Where project-level customization of an upstream skill lives. This main-native
# Path remains the single source; renderer strings derive their `_bmad` spelling
# from it so the install and validation surfaces cannot drift.
CUSTOMIZE_DIR = Path("_bmad") / "custom"

# BMAD's project-local configuration and tooling root. Renderer paths derive from
# this one spelling so the validate-side checks in this phase and the worktree seed
# added later cannot drift.
BMAD_DIR = CUSTOMIZE_DIR.parent.as_posix()

# Since BMAD-METHOD PR #2601 a skill's SKILL.md can be a renderer stub that shells
# out to this project-local script. Its absence makes the session HALT before the
# dev workflow can write a spec or result, so a content-confirmed stub makes this a
# preflight problem rather than a best-effort advisory.
RENDERER_SCRIPT_REL = f"{BMAD_DIR}/scripts/render_skill.py"
RENDERER_SCRIPT_MARKER = "render_skill.py"

# The renderer currently imports this sibling helper at module scope. Require it
# only when the installed script still names that import surface; a false positive
# would refuse every run and has no --force escape hatch.
RENDERER_CONFIG_UTILS_REL = f"{BMAD_DIR}/scripts/config_utils.py"
RENDERER_CONFIG_UTILS_MARKER = "config_utils"
RENDERER_SCRIPT_UNIT_REL: tuple[str, ...] = (
    RENDERER_SCRIPT_REL,
    RENDERER_CONFIG_UTILS_REL,
)

# The renderer's only required project-global config layer. This is deliberately
# not `_bmad/bmm/config.yaml`, which configures bmad-loop's artifact paths.
CENTRAL_CONFIG_REL = f"{BMAD_DIR}/config.toml"

# The renderer surface a worktree must carry, in the exact strings provisioning
# reports when it comes up short. Worktree seeding reports these two from dedicated
# completeness checks, and escalates only when a renderer stub is what resolved.
BMAD_SCRIPTS_SEED_REL = f"{BMAD_DIR}/scripts"
RENDERER_SEED_SENTINELS: tuple[str, ...] = (BMAD_SCRIPTS_SEED_REL, CENTRAL_CONFIG_REL)

# The skill-relative render entry plus snapshot-reference grammar. The regex is a
# byte-for-byte mirror of BMAD-METHOD main's render_skill.py `_SNAPSHOT_TOKEN` at
# 57e70562e3776b47bce1a54710f1edb1f0bd3618. Loosening it invents failures the
# renderer ignores; tightening it misses a real HALT.
RENDERER_ENTRY_REL = "workflow.md"
SNAPSHOT_TOKEN_RE = re.compile(r"\[\[bmad-snapshot:([A-Za-z0-9_./-]+\.md)\]\]")

# Renderer output is regenerated with checkout-absolute paths and must never be
# copied into a worktree or committed. BMAD_SEED_EXCLUDES skips it while seeding
# `_bmad/`; RENDER_DIR_REL is the one spelling init gitignores and validate checks.
RENDER_DIR_NAME = "render"
BMAD_SEED_EXCLUDES = (RENDER_DIR_NAME,)
RENDER_DIR_REL = f"{BMAD_DIR}/{RENDER_DIR_NAME}"

# Upstream skills the orchestrator invokes but does NOT bundle in the wheel — the
# BMad Method (bmm) module installs them. Each must exist in every ``trees`` entry —
# callers pass the DEV_PRIMITIVE_ROLES trees — and carry its marker files (a
# half-installed or pre-automation skill is caught by the `bmad-loop validate`
# preflight). `{skill: (marker-rel-path, ...)}`.
#   - the dev primitive — always required, and never substitutable. Its entry is
#     keyed on the LEGACY name because this map doubles as the "lay down a pre-rename
#     install" catalog; missing_base_skills does NOT walk it for the primitive, it
#     resolves the installed name per tree first (resolve_dev_primitive).
#   - the two review hunters v6.10.0 ships. These are only the FALLBACK review
#     requirement, used when the installed skill's shape can't be read: normally the
#     reviewers are derived per tree from the dev primitive itself
#     (resolve_review_layers), because which skills the review step invokes is a
#     property of that skill version, not of a catalog pinned in here (#260). Three
#     shapes are read: step-04 prose (v6.10.0), [[workflow.review_layers]]
#     (v6.10-6.12) and the v7 [[workflow.quick_lenses]]/[[workflow.thorough_lenses]]
#     sets. Neither hunter exists upstream any more, so a v7 tree must never land on
#     this fallback just because its shape went unread.
# bmad-review-verification-gap is not in the fallback set: no tagged BMAD-METHOD
# release ships it standalone (on current sources it is a thin forwarder to the
# merged bmad-review), so demanding it of every project made `validate`
# unsatisfiable on real installs. A project whose review layers DO name it still has
# it required — by derivation from its own config, not by this list.
DEV_BASE_SKILLS = {
    DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS,
    "bmad-review-adversarial-general": (),
    "bmad-review-edge-case-hunter": (),
}
# The merged lens-based reviewer (BMAD-METHOD core-streamline). It satisfies the
# layer topology of the releases that hand off to it: step-04 driven off
# customize.toml's [[workflow.review_layers]], with the hunter layers each invoking
# bmad-review with one lens. On 6.11 sources the same four layers (blind-hunter,
# edge-case-hunter, verification-gap, intent-alignment) invoke no skill at all —
# two of them read the primitive's own review-prompts/*.md, two carry their prompt
# inline — so that tree derives an empty `required` map, which is satisfied rather
# than unsatisfiable: _review_findings
# falls back to the static catalog only when the resolution is None (an unreadable
# shape), never because it resolved to requiring nothing. Both topologies stay
# supported; this constant is named here for the fallback path only, and the derived
# path sees it named in the layers themselves. The v7 lens sets are the 6.11 shape
# again: every shipped lens says "Do not invoke any skill", so they derive nothing.
MERGED_REVIEW_SKILL = "bmad-review"
# The DEV_BASE_SKILLS entries MERGED_REVIEW_SKILL subsumes. bmad-dev-auto (the dev
# primitive) is NOT here — the merged reviewer never substitutes for it.
_REVIEW_LAYER_SKILLS = frozenset(
    {"bmad-review-adversarial-general", "bmad-review-edge-case-hunter"}
)
# Every non-bundled skill that might need copying into an isolated worktree: the
# preflight set above plus the merged reviewer and the pre-consolidation standalone
# verification-gap forwarder (carried so a hand-installed forwarder still resolves,
# never validated). provision_worktree skips skills the main repo lacks, so this
# copy-if-present superset is safe in both directions.
# BOTH primitive eras are listed: a worktree must carry whichever one the main
# checkout has, and copy-if-present makes naming both free. Adding the new name here
# is what keeps isolation working across the rename — provisioning unions this
# catalog with the resolved review layers, and the layers never name the primitive.
BASE_SKILLS = {
    DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS,
    **DEV_BASE_SKILLS,
    "bmad-review-verification-gap": (),
    MERGED_REVIEW_SKILL: (),
}

# How the dev primitive names a skill it hands a review off to, in both shapes:
# "Invoke the `bmad-review` skill with only the `adversarial` lens" (a
# customize.toml review layer) and "Invoke the `bmad-review-edge-case-hunter`
# skill on this diff" (pre-consolidation step-04). Deliberately narrow —
# backticked, `bmad-` prefixed — because a false match here is a false FAIL,
# the exact failure mode #260 was.
_INVOKE_SKILL_RE = re.compile(r"[Ii]nvoke the `(bmad-[a-z0-9-]+)` skill")
# Any backticked bmad-* token in a layer's instruction. What this matches and
# _INVOKE_SKILL_RE does not is a skill reference we cannot confirm is an
# invocation — upstream itself writes "use the `bmad-code-review` skill"
# elsewhere, so the narrow phrasing is a convention, not a contract. Such a
# reference is reported as a WARNING and never hard-required: an override may
# legitimately mention a skill it does not invoke, and blocking on that would
# rebuild #260's false FAIL. Lens names (`adversarial`) lack the prefix, so the
# shipped layers add nothing here.
_SKILL_REF_RE = re.compile(r"`(bmad-[a-z0-9-]+)`")


def _customize_overrides(skill: str) -> tuple[Path, ...]:
    """Project overrides of ``skill``'s shipped customize.toml, in precedence order
    (later wins), per customize.toml's own header. The `.user.toml` layer is personal
    and gitignored by the upstream installer.

    Takes the RESOLVED primitive name and reads that pair ONLY — never both eras.
    Upstream's own resolver keys on the skill directory, so on a renamed project the
    legacy pair is simply not read at run time; merging it in here would make the
    preflight resolve layers the session never applies, which is the exact
    disagreement :func:`resolve_review_layers` exists to prevent. The orphaned file
    is surfaced instead, as the ``skills.customize-legacy`` warning in
    :func:`dev_primitive_warnings`.
    """
    return (
        CUSTOMIZE_DIR / f"{skill}.toml",
        CUSTOMIZE_DIR / f"{skill}.user.toml",
    )


# A skill question's tree argument: a plain tree string (a project-only scope over
# that one tree, exactly as before user roots existed) or a :class:`SkillScope`
# from :func:`skill_locate.scope_for`. Every question below resolves a skill
# through :func:`skill_locate.locate`, so the copy a check reads is the copy the
# session loads.
SkillTree = str | SkillScope


def _scope_items(trees: Iterable[SkillTree]) -> list[SkillScope]:
    """``trees`` as scopes, deduplicated in first-seen order."""
    return list(dict.fromkeys(as_scope(tree) for tree in trees))


def _skill_dir(project: Path, scope: SkillScope, name: str) -> Path:
    """Where ``name``'s files are read: the located copy's folder, else the primary
    tree's spelling of it (absent or SKILL.md-less), which is exactly the path a
    plain string tree has always read."""
    found = skill_locate.locate(project, scope, name)
    return found.path if found is not None else project / scope.tree / name


def _root_detail(found: Located | None) -> dict[str, str]:
    """The additive ``root`` detail entry for a copy outside the primary tree."""
    return {} if found is None or found.primary else {"root": found.root}


def _searched_detail(scope: SkillScope) -> dict[str, list[str]]:
    """The additive ``searched`` detail entry: every location a missing skill was
    looked for, when that is more than the primary tree alone."""
    searched = list(scope.project_trees())
    if scope.resolve_user:
        searched += [root.spelling for root in scope.user_roots if not root.unavailable]
    return {"searched": searched} if len(searched) > 1 else {}


def _primitive_copy(project: Path, tree: SkillTree) -> Located | None:
    """The located dev primitive :func:`resolve_dev_primitive` names, or None."""
    scope = as_scope(tree)
    new = skill_locate.locate(project, scope, DEV_PRIMITIVE_NEW)
    if new is not None:
        return new
    legacy = skill_locate.locate(project, scope, DEV_PRIMITIVE_LEGACY)
    if legacy is not None and all(
        _is_file(legacy.path / marker) for marker in DEV_PRIMITIVE_MARKERS
    ):
        return legacy
    return None


def resolve_dev_primitive(project: Path, tree: SkillTree) -> str | None:
    """The dev-primitive skill name to drive in ``tree``, or None when none is usable.

    Prefers :data:`DEV_PRIMITIVE_NEW`; falls back to :data:`DEV_PRIMITIVE_LEGACY`
    only when that install is marker-complete, which is exactly what the post-rename
    forwarding shim is not (see the constants block). None means "fail the preflight"
    — never "drive the old name and hope".

    The new name needs only its SKILL.md to *resolve*: completeness is reported by
    :func:`missing_base_skills` against the resolved dir. Requiring markers here
    instead would make a truncated bmad-build-auto silently resolve to a legacy
    install (or to the shim's failure message), hiding the real problem.

    Each name is located through ``tree``'s scope (:func:`skill_locate.locate`), so a
    user-root copy resolves only when the scope says the CLI would load it.
    """
    found = _primitive_copy(project, tree)
    return found.name if found is not None else None


def _shim_copy(project: Path, tree: SkillTree) -> Located | None:
    """The located legacy-named skill when it is only a forwarding shim (SKILL.md
    present, at least one marker absent), else None."""
    legacy = skill_locate.locate(project, as_scope(tree), DEV_PRIMITIVE_LEGACY)
    if legacy is None:
        return None
    if any(not (legacy.path / marker).is_file() for marker in DEV_PRIMITIVE_MARKERS):
        return legacy
    return None


def _is_dev_primitive_shim(project: Path, tree: SkillTree) -> bool:
    """True when ``tree`` holds a legacy-named skill that is only a forwarding shim
    (SKILL.md present, at least one marker absent). Selects the failure *message* in
    :func:`missing_base_skills`; it is never a resolution input."""
    return _shim_copy(project, tree) is not None


def _is_renderer_stub(skill_dir: Path) -> bool:
    """Whether ``skill_dir`` delegates to the project renderer.

    Content, not the skill's era/name, is the discriminator. An unreadable or
    non-UTF-8 SKILL.md cannot prove the renderer is involved, so this fails open;
    the ordinary marker checks still report the damaged skill tree.
    """
    try:
        skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return RENDERER_SCRIPT_MARKER in skill_md


def _renderer_unit_required(project: Path, rel: str) -> bool:
    """Whether the installed renderer requires project-relative unit member ``rel``.

    The entry point is unconditional. The sibling helper is content-keyed because
    it is required only while ``render_skill.py`` imports it; this preflight has no
    force override, so the installed script is the honest compatibility boundary.
    An absent/unreadable script already earns the entry-point finding and does not
    also fabricate a helper diagnosis.
    """
    if rel != RENDERER_CONFIG_UTILS_REL:
        return True
    try:
        script = (project / RENDERER_SCRIPT_REL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return RENDERER_CONFIG_UTILS_MARKER in script


def _absent_renderer_sources(skill_dir: Path) -> list[str]:
    """Required renderer sources absent from ``skill_dir``, as POSIX rels.

    This validates the two statically decidable source HALTs: the hard-coded
    ``workflow.md`` entry and any ``[[bmad-snapshot:...]]`` target declared by a
    Markdown source. Missing config-token values are deliberately outside this
    presence-only check (#407).

    The era guard lives here: an inline pre-renderer SKILL.md legitimately has no
    workflow entry, so asking it renderer questions would refuse a healthy install.

    The ``rglob`` walk deliberately mirrors upstream
    ``render_skill.py::_load_sources`` and must not be unified with
    :func:`_copy_traversable`'s ``iterdir`` recursion. ``rglob`` does not descend a
    symlinked sub-directory; the copier does. Using the copier's enumeration here
    would invent sources the renderer never loads and turn a guaranteed HALT green.

    Upstream keys nested sources by POSIX relative path and excludes every basename
    ``SKILL.md``. :func:`_is_file` enforces filesystem totality, including the FIFO
    guard, before any source is read. Remaining read/decode faults fail open because
    they have different remediation from an absent declared source.
    """
    if not _is_renderer_stub(skill_dir):
        return []
    sources = {
        path.relative_to(skill_dir).as_posix(): path
        for path in skill_dir.rglob("*.md")
        if path.name != "SKILL.md" and _is_file(path)
    }
    absent = [] if RENDERER_ENTRY_REL in sources else [RENDERER_ENTRY_REL]
    for path in sources.values():
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        absent.extend(target for target in SNAPSHOT_TOKEN_RE.findall(body) if target not in sources)
    return sorted(set(absent))


def renderer_stub_resolved(project: Path, trees: Sequence[SkillTree]) -> bool:
    """Whether any active tree resolves to a renderer-backed dev primitive.

    Resolution is per tree and deduplicated exactly like :func:`missing_base_skills`.
    Public because the engine's seed-escalation decision reuses this exact preflight
    discriminator rather than re-deriving one (`worktree_flow`).
    """
    for scope in _scope_items(trees):
        found = _primitive_copy(project, scope)
        if found is not None and _is_renderer_stub(found.path):
            return True
    return False


def dev_primitive_or_default(project: Path, tree: SkillTree | None) -> str:
    """Total form of :func:`resolve_dev_primitive` for callers that need a name.

    A prompt string — and a path this module has to probe *somewhere* to report on —
    always has to name something, and the preflight has already refused the
    unresolvable cases before any session is spawned. So an unresolvable tree (and a
    None tree, which is what an adapter with no profile reports) falls back to the
    legacy name rather than raising into prompt construction."""
    if tree is None:
        return DEV_PRIMITIVE_LEGACY
    return resolve_dev_primitive(project, tree) or DEV_PRIMITIVE_LEGACY


class ReviewResolution(NamedTuple):
    """Which skills the installed dev primitive's review step actually invokes.

    ``source`` is the file it was read from (for the finding's detail).
    ``required`` maps each invoked skill to the review-layer ids invoking it —
    empty ids for the pre-consolidation shape, which has no layers. ``advisory``
    is the same shape for references we cannot confirm will run (see
    :data:`_SKILL_REF_RE` and ``when``-gated layers): missing ones warn, never
    fail. ``active_layers`` names every layer with a non-empty ``instruction`` —
    all of them disabled is a run that HALTs. ``unreadable`` names override files
    that failed to parse.

    ``lens_sets`` names the v7 lens sets read (``("quick", "thorough")``), and is
    empty for every other shape; ``active_layers`` then spans both sets, and
    ``active_sets`` names the sets holding at least one enabled lens — a ``quick`` or
    ``thorough`` selection launches only its own set. ``selection`` is the resolved
    ``workflow.review`` string of that shape, or None when no string value is
    configured. All three trail with defaults so every positional construction of
    the older shapes stays valid.
    """

    source: str
    required: dict[str, tuple[str, ...]]
    advisory: dict[str, tuple[str, ...]]
    layer_driven: bool
    active_layers: tuple[str, ...]
    unreadable: tuple[str, ...]
    lens_sets: tuple[str, ...] = ()
    selection: str | None = None
    active_sets: tuple[str, ...] = ()

    def skills(self) -> tuple[str, ...]:
        """Every skill this review step may invoke, required or advisory."""
        return tuple(dict.fromkeys((*self.required, *self.advisory)))


def _read_toml(path: Path) -> dict[str, Any] | None:
    """Parse a TOML file, or None if it is absent/unreadable/malformed."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _layers_of(data: Any) -> list[Any]:
    """The ``[[workflow.review_layers]]`` array, or [] for any other shape.

    Every hop is type-guarded independently: `workflow` is only a table by
    convention, and a syntactically valid `workflow = "..."` would otherwise
    raise AttributeError straight out of the preflight — crashing validate, run,
    resume and sweep on a file whose only sin is being misconfigured.
    """
    workflow = data.get("workflow") if isinstance(data, dict) else None
    layers = workflow.get("review_layers") if isinstance(workflow, dict) else None
    return list(layers) if isinstance(layers, list) else []


# The v7 lens sets (BMAD-METHOD #2861), keyed by the `workflow.review` value that
# selects each: `[[workflow.quick_lenses]]` and `[[workflow.thorough_lenses]]`.
LENS_SETS = {"quick": "quick_lenses", "thorough": "thorough_lenses"}
# Every `workflow.review` value v7 bmad-build-auto accepts: its workflow.md HALTs
# the run on any other ("workflow.review must be none, quick, thorough, or auto").
REVIEW_SELECTIONS = ("none", "quick", "thorough", "auto")


def _lens_sets_of(data: Any) -> dict[str, list[Any]]:
    """The v7 lens arrays present in ``data``, as ``{"quick": [...], "thorough": [...]}``.

    A set appears only when its key holds an array — presence is what tells the lens
    shape apart from the others, so an absent set is left out rather than reported
    as ``[]``. Every hop is type-guarded as in :func:`_layers_of`.
    """
    workflow = data.get("workflow") if isinstance(data, dict) else None
    if not isinstance(workflow, dict):
        return {}
    found: dict[str, list[Any]] = {}
    for name, key in LENS_SETS.items():
        lenses = workflow.get(key)
        if isinstance(lenses, list):
            found[name] = list(lenses)
    return found


def _review_selection_of(data: Any) -> str | None:
    """``workflow.review`` as text, or None only when the key is absent.

    A present non-string value (``review = false``) is not dropped: v7's template
    HALTs on it like on any unknown word, so it comes back as its TOML literal
    (``false``, ``1``, ``["quick"]``). That text never equals a valid selection —
    those are bare words only a string can produce — so the caller reports it.
    """
    workflow = data.get("workflow") if isinstance(data, dict) else None
    if not isinstance(workflow, dict) or "review" not in workflow:
        return None
    selection = workflow["review"]
    if isinstance(selection, str):
        return selection
    return json.dumps(selection, default=str)


# BMAD's own merge keys for arrays of tables, in detection precedence order.
_KEYED_MERGE_FIELDS = ("code", "id")


class _MalformedMergeKey(ValueError):
    """An array of tables keys on a value that cannot identify an entry (anything but
    a non-empty string, e.g. ``id = ["quick"]`` or ``id = 1``) — BMAD v7's resolver
    rejects the whole customization on it rather than merging."""


def _keyed_merge_field(items: list[Any]) -> str | None:
    """The key an array of tables merges on, or None to append.

    Port of `_detect_keyed_merge_field` in BMAD-METHOD
    `src/scripts/resolve_customization.py`. EVERY item — base and override
    combined — must be a table carrying the same key, and `code` is checked
    before `id`; a mixed or key-less array falls through to append. Guessing
    differently here means the preflight requires a different skill set than the
    resolver the run actually uses.
    """
    if not items or not all(isinstance(item, dict) for item in items):
        return None
    for candidate in _KEYED_MERGE_FIELDS:
        if all(item.get(candidate) is not None for item in items):
            return candidate
    return None


def _merge_layer_arrays(base: list[Any], override: list[Any]) -> list[Any]:
    """Merge two arrays of tables the way BMAD's resolver does.

    Port of `_merge_arrays`/`_merge_by_key` in BMAD-METHOD
    `src/scripts/resolve_customization.py`: keyed merge when the combined array
    opts into one (matching keys replace in place, new keys append), plain
    concatenation otherwise.

    Raises :class:`_MalformedMergeKey` when the chosen key holds anything but a
    non-empty string, as v7's ``_detect_keyed_merge_field`` raises ``ConfigError`` —
    and an array or table key would otherwise crash the preflight with ``TypeError``.
    """
    key = _keyed_merge_field(base + override)
    if key is None:
        return base + override
    for item in base + override:
        if not isinstance(item[key], str) or not item[key]:
            raise _MalformedMergeKey(f"`{key}` = {item[key]!r} is not a valid array-entry key")
    result: list[Any] = []
    index_by_key: dict[Any, int] = {}
    for item in base:
        if not isinstance(item, dict):
            continue
        if item.get(key) is not None:
            index_by_key[item[key]] = len(result)
        result.append(dict(item))
    for item in override:
        if not isinstance(item, dict):
            result.append(item)
            continue
        item_key = item.get(key)
        if item_key is not None and item_key in index_by_key:
            result[index_by_key[item_key]] = dict(item)
        else:
            if item_key is not None:
                index_by_key[item_key] = len(result)
            result.append(dict(item))
    return result


class _MergedReview(NamedTuple):
    """A primitive's review config with project overrides applied, in every shape.

    ``layers`` is the merged ``review_layers`` array. ``lens_shape`` is True when the
    SHIPPED config carries a lens set and no review layer — the v7 primitive, whose
    run reads only ``lens_sets`` (each merged independently) and ``selection``.
    """

    layers: list[Any]
    unreadable: tuple[str, ...]
    lens_shape: bool
    lens_sets: dict[str, list[Any]]
    selection: str | None


def _merged_review_layers(project: Path, tree: SkillTree, skill: str) -> _MergedReview | None:
    """The skill's shipped review layers with project overrides applied.

    ``skill`` is the resolved dev-primitive name — the shipped config and its
    overrides are read from the SAME era, because that is what the run does.

    Returns a :class:`_MergedReview`, or None when the skill's OWN customize.toml is
    absent or unparseable — the one case that genuinely means "shape unknown", so
    the caller falls back to the static catalog.

    An unparseable OVERRIDE is not that case: the layer-era resolver warns and
    treats it as empty, still resolving every other layer, so the preflight leaves
    it out the same way and reports it separately — a warning there, a problem on
    a v7 tree, whose strict loader refuses to render the skill at all.

    The lens sets merge exactly as the layers do, each set on its own (BMAD's
    resolver deep-merges each array of tables by its key), and ``workflow.review``
    is a scalar: the last value wins, string or not.

    The shape is decided by the SHIPPED file, not the merge: a v7 run reads only the
    lens sets, so a ``review_layers`` override left over from a v6 install is inert
    there and must not pull the preflight onto the layer path — that would require
    skills the run never invokes. A shipped file carrying a review layer keeps the
    layer path whatever lens tables it also carries (the v6.10-6.12 contract).

    The shipped ``customize.toml`` is read from the copy ``tree``'s scope locates
    (a user-root copy when the session would load that one); the overrides are
    always the project's own ``_bmad/custom/`` files, wherever the skill lives.
    """
    data = _read_toml(_skill_dir(project, as_scope(tree), skill) / "customize.toml")
    if data is None:
        return None
    layers = _layers_of(data)
    lens_sets = _lens_sets_of(data)
    lens_shape = bool(lens_sets) and not layers
    selection = _review_selection_of(data)
    unreadable: list[str] = []
    for rel in _customize_overrides(skill):
        override = project / rel
        if not override.is_file():
            continue
        extra = _read_toml(override)
        if extra is None:
            unreadable.append(rel.as_posix())
            continue
        try:
            merged_layers = _merge_layer_arrays(layers, _layers_of(extra))
            merged_sets = {
                name: _merge_layer_arrays(lens_sets.get(name, []), lenses)
                for name, lenses in _lens_sets_of(extra).items()
            }
        except _MalformedMergeKey:
            # reported with the unparseable overrides; the file is left out whole
            unreadable.append(rel.as_posix())
            continue
        layers = merged_layers
        lens_sets.update(merged_sets)
        override_selection = _review_selection_of(extra)
        if override_selection is not None:
            selection = override_selection
    return _MergedReview(layers, tuple(unreadable), lens_shape, lens_sets, selection)


def _layer_id(layer: dict[str, Any], index: int, label: str = "") -> str:
    """A layer's id for reporting — positional when it declares none, prefixed with
    ``label`` (a lens set's name) so positions in two sets cannot collide."""
    lid = layer.get("id")
    return lid if isinstance(lid, str) and lid else f"{label}#{index + 1}"


def _collect_layer_skills(
    layers: list[Any],
    required: dict[str, list[str]],
    advisory: dict[str, list[str]],
    active: list[str],
    label: str = "",
) -> None:
    """Fold one array of review layers (or lenses) into the requirement buckets.

    A non-gated layer's invocation phrasing is required; a ``when``-gated layer's
    invocations, and any bmad-* token not tied to an invocation phrasing, are
    advisory. Empty-``instruction`` layers are disabled and contribute nothing.
    """
    for index, layer in enumerate(layers):
        if not isinstance(layer, dict):
            continue
        instruction = layer.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            continue
        layer_id = _layer_id(layer, index, label)
        active.append(layer_id)
        when = layer.get("when")
        gated = isinstance(when, str) and bool(when.strip())
        invoked = _INVOKE_SKILL_RE.findall(instruction)
        # A gated layer's invocations are advisory; so is any bmad-* token we
        # can't tie to an invocation phrasing, in either kind of layer.
        hard = [] if gated else invoked
        soft = [s for s in _SKILL_REF_RE.findall(instruction) if gated or s not in invoked]
        for bucket, skills in ((required, hard), (advisory, soft)):
            for skill in skills:
                ids = bucket.setdefault(skill, [])
                if layer_id not in ids:
                    ids.append(layer_id)


def resolve_review_layers(project: Path, tree: SkillTree) -> ReviewResolution | None:
    """Read the review skills this project will really invoke, or None if unknown.

    The primitive's installed NAME is resolved from disk here rather than taken as
    an argument (:func:`dev_primitive_or_default`): both call sites — the preflight
    and worktree provisioning — hold exactly ``(project, tree)`` and would otherwise
    each compute the same value to hand back. On a renamed project the legacy paths
    are simply absent, so without this the resolution silently returns None and the
    caller degrades to the static catalog — quietly seeding a worktree with the
    wrong reviewers instead of the ones this project configured.

    Post-consolidation the primitive is layer-driven: each
    ``[[workflow.review_layers]]`` entry carries its whole execution recipe, and a
    layer that runs a skill names it inline (an empty ``instruction`` disables the
    layer, and a layer may legitimately name no skill at all — `intent-alignment`
    is a self-contained prompt). Pre-consolidation, ``step-04-review.md`` names its
    reviewers directly instead.

    Reading whichever is installed keeps the preflight honest as upstream moves:
    a project whose configured layers invoke a skill it does not have is otherwise
    green here and broken on every dev run (#260). None means the shape could not
    be determined, so the caller falls back to the static catalog.

    A ``when``-gated layer contributes ADVISORY requirements only: step-04 skips
    every layer whose condition does not hold, and that condition is evaluated by
    the model in run context — undecidable here, so hard-requiring its skill would
    be a false FAIL.

    BMAD v7 replaced the layers with two lens sets, ``[[workflow.quick_lenses]]``
    and ``[[workflow.thorough_lenses]]``, selected per run by ``workflow.review``.
    Each lens is read with the same per-layer rule, over BOTH sets: the selection
    that runs is not knowable from config (``auto`` follows the route the model
    resolves, the invocation may ``--set workflow.review=...``, and bmad-loop's own
    ``[tickets] thorough_review`` asks for ``thorough``), so any enabled lens may
    run — the same rule that requires every enabled review layer. Shape precedence
    is decided by :func:`_merged_review_layers`: a review-layer config keeps the
    layer path, a v7 config takes the lens path, and anything else falls to step-04.
    """
    # `primitive`, not `skill`: the layer loop below binds `skill` to each INVOKED
    # review skill, and the step-04 fallback after it reads this name as a directory.
    # Sharing one name is safe only while the layer branch returns first — a
    # shadowing this function should not be one edit away from.
    primitive = dev_primitive_or_default(project, tree)
    merged = _merged_review_layers(project, tree, primitive)
    if merged is None:
        return None
    unreadable = merged.unreadable
    if merged.lens_shape or merged.layers:
        required: dict[str, list[str]] = {}
        advisory: dict[str, list[str]] = {}
        active: list[str] = []
        active_sets: list[str] = []
        if merged.lens_shape:
            for name, lenses in merged.lens_sets.items():
                before = len(active)
                _collect_layer_skills(lenses, required, advisory, active, name)
                if len(active) > before:
                    active_sets.append(name)
        else:
            _collect_layer_skills(merged.layers, required, advisory, active)
        return ReviewResolution(
            "customize.toml",
            {s: tuple(i) for s, i in required.items()},
            # never warn about a skill another layer already hard-requires
            {s: tuple(i) for s, i in advisory.items() if s not in required},
            True,
            tuple(active),
            unreadable,
            tuple(merged.lens_sets) if merged.lens_shape else (),
            merged.selection if merged.lens_shape else None,
            tuple(active_sets),
        )
    try:
        step04 = (_skill_dir(project, as_scope(tree), primitive) / "step-04-review.md").read_text(
            encoding="utf-8"
        )
    except (OSError, UnicodeDecodeError):
        return None
    # step-04 is a whole prose document rather than a self-contained execution
    # recipe, so only the invocation phrasing counts here — a backticked mention
    # anywhere in it is not evidence of a handoff.
    named = dict.fromkeys(_INVOKE_SKILL_RE.findall(step04), ())
    if not named:
        return None
    return ReviewResolution("step-04-review.md", dict(named), {}, False, (), unreadable)


# Stories mode (folder+id dispatch, BMAD-METHOD #2549) needs a *newer* dev primitive
# than sprint mode: one whose step-01 routes a spec-folder + story-id invocation.
# File existence (missing_base_skills) can't tell the two skill versions apart, so
# a content probe confirms the merged dispatch protocol is present. This literal is
# stable prose in the merged step-01 ("this is a **folder+id dispatch**").
# STORIES_PROBE_SKILL names the FALLBACK era only — the probe runs against the skill
# resolve_dev_primitive picked for that tree, so a bmad-build-auto install is probed
# under its own name.
STORIES_PROBE_SKILL = DEV_PRIMITIVE_LEGACY
STORIES_PROBE_FILE = "step-01-clarify-and-route.md"
STORIES_PROBE_TEXT = "folder+id dispatch"


def _primitive_probe(
    project: Path, scope: SkillScope, found: Located | None, name: str
) -> tuple[str, str, str, Path]:
    """``(tree, skill, rel, path)`` of the dev primitive's file ``name``: the located
    copy's, or — nothing resolved — :data:`DEV_PRIMITIVE_NEW`'s under the primary
    tree, the name to install. ``rel`` is the skill folder as messages show it."""
    if found is None:
        rel = f"{scope.tree}/{DEV_PRIMITIVE_NEW}"
        return scope.tree, DEV_PRIMITIVE_NEW, rel, project / rel / name
    return scope.tree, found.name, found.display, found.path / name


def missing_stories_support(
    project: Path, trees: Sequence[SkillTree], *, skip_unresolved: bool = False
) -> list[Finding]:
    """Problems for stories mode's stricter dev-primitive requirement.

    Sprint mode drives any dev primitive; stories mode needs the folder+id
    dispatch flow, which older skill versions lack. For every ``trees`` entry —
    callers pass the :data:`DEV_PRIMITIVE_ROLES` trees, since only a dev or review
    session ever dispatches one of these — confirm
    ``<resolved-primitive>/step-01-clarify-and-route.md`` exists and carries the
    dispatch-protocol marker. Returns one problem :class:`Finding` per tree lacking
    it (empty = OK). Callers gate this on stories mode only — sprint-mode runs must
    not require the newer skill.

    The two failures are separate check ids because they are separate conditions
    with separate remediations: ``-missing`` is a half install (reinstall the
    module), ``-stale`` is an install that is simply too old (update it).

    A tree whose primitive does not resolve is probed under
    :data:`DEV_PRIMITIVE_NEW` — the name to install — and reported ``-missing``.
    ``skip_unresolved`` drops such a tree instead: pass it only from a caller that
    runs :func:`missing_base_skills` over the same trees, which already reports it
    (``skills.base-missing``/``-shim``) and keeps the run refused."""
    problems: list[Finding] = []
    for scope in _scope_items(trees):
        found = _primitive_copy(project, scope)
        if found is None and skip_unresolved:
            continue
        tree, skill, rel, probe = _primitive_probe(project, scope, found, STORIES_PROBE_FILE)
        detail = {"tree": tree, "skill": skill, "file": STORIES_PROBE_FILE, **_root_detail(found)}
        try:
            text = probe.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # OSError = the probe file is absent/unreadable; UnicodeDecodeError = it
            # exists but is binary/non-UTF-8 (a corrupted skill tree). Either way the
            # dispatch-protocol marker can't be confirmed, so report a problem rather
            # than letting the decode error escape and crash the whole preflight.
            problems.append(
                Finding(
                    "skills.stories-dispatch-missing",
                    "problem",
                    f"{rel}/{STORIES_PROBE_FILE} not found — stories "
                    f"mode needs folder+id dispatch; update the BMad Method (bmm) module",
                    detail,
                )
            )
            continue
        if STORIES_PROBE_TEXT not in text:
            problems.append(
                Finding(
                    "skills.stories-dispatch-stale",
                    "problem",
                    f"{rel} lacks folder+id dispatch (no "
                    f"{STORIES_PROBE_TEXT!r} in {STORIES_PROBE_FILE}) — stories mode needs a "
                    f"newer {skill}; update the bmm module",
                    {**detail, "marker": STORIES_PROBE_TEXT},
                )
            )
    return problems


# BMAD v7 ticket-tree mode. The project's ticket-tree script, which bmad-loop and
# bmad-build-auto both run; it is also the v7 era marker (bmadconfig.V7_MARKER_REL).
TICKETS_SCRIPT_REL = bmadconfig.V7_MARKER_REL.as_posix()
# The repo-vs-tracker store choice the script reads (`[tickets] store`, default repo).
TICKETS_STORE_CONFIG_REL = f"{CUSTOMIZE_DIR.as_posix()}/ticketing-store-config.toml"
# The method module's install record, relative to a skill tree: `[bmod] version`
# names the installed BMAD-METHOD release. Display only.
BMOD_METHOD_MANIFEST = "bmod-method/bmod.toml"
BMOD_METHOD_SKILL = "bmod-method"
# A dev primitive that dispatches `ticket <ref>` from the tree resolves it with
# `uv run {project-root}/_bmad/method/scripts/tickets.py ... find <ref>` in its
# step-01; an older one has no ticket route. The marker is that script path,
# stable across the step's prose.
TICKETS_PROBE_FILE = STORIES_PROBE_FILE
TICKETS_PROBE_TEXT = "method/scripts/tickets.py"


def _bmod_version(manifest: Path) -> str | None:
    """``[bmod] version`` of one ``bmod.toml``, or None."""
    data = _read_toml(manifest)
    bmod = data.get("bmod") if data is not None else None
    version = bmod.get("version") if isinstance(bmod, dict) else None
    return version.strip() if isinstance(version, str) and version.strip() else None


def bmod_method_version(project: Path, trees: Sequence[SkillTree]) -> str | None:
    """``[bmod] version`` of the first ``<tree>/bmod-method/bmod.toml`` that has
    one, or None. Display only: nothing gates on it. Each tree's manifest is read
    from the ``bmod-method`` copy its scope locates."""
    for scope in _scope_items(trees):
        version = _bmod_version(_skill_dir(project, scope, BMOD_METHOD_SKILL) / "bmod.toml")
        if version is not None:
            return version
    return None


def missing_tickets_support(
    project: Path, trees: Sequence[SkillTree], *, skip_unresolved: bool = False
) -> list[Finding]:
    """Problems for tickets mode's dev-primitive requirement: the resolved
    primitive's ``step-01-clarify-and-route.md`` must route a ticket from the tree
    (it carries :data:`TICKETS_PROBE_TEXT`). One problem :class:`Finding` per
    ``trees`` entry lacking it; callers gate this on tickets mode only.

    ``-missing`` (the step file is absent or unreadable: a half install) and
    ``-stale`` (an install too old to know the ticket tree) are separate ids, and an
    unresolved primitive is named and ``skip_unresolved`` honoured, as in
    :func:`missing_stories_support`."""
    problems: list[Finding] = []
    for scope in _scope_items(trees):
        found = _primitive_copy(project, scope)
        if found is None and skip_unresolved:
            continue
        tree, skill, rel, probe = _primitive_probe(project, scope, found, TICKETS_PROBE_FILE)
        detail = {"tree": tree, "skill": skill, "file": TICKETS_PROBE_FILE, **_root_detail(found)}
        try:
            text = probe.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            problems.append(
                Finding(
                    "skills.tickets-dispatch-missing",
                    "problem",
                    f"{rel}/{TICKETS_PROBE_FILE} not found — tickets mode "
                    f"needs a dev primitive that dispatches from the ticket tree; "
                    f"update the BMad Method module",
                    detail,
                )
            )
            continue
        if TICKETS_PROBE_TEXT not in text:
            problems.append(
                Finding(
                    "skills.tickets-dispatch-stale",
                    "problem",
                    f"{rel} cannot dispatch from the ticket tree (no "
                    f"{TICKETS_PROBE_TEXT!r} in {TICKETS_PROBE_FILE}) — tickets mode needs "
                    f"a newer {skill}; update the BMad Method module",
                    {**detail, "marker": TICKETS_PROBE_TEXT},
                )
            )
    return problems


def _ticket_store(project: Path) -> tuple[str | None, str]:
    """The ticket store ``tickets.py`` would use — ``[tickets] store`` of
    :data:`TICKETS_STORE_CONFIG_REL`, ``"repo"`` when the file, the table or the
    value is absent or blank, as upstream reads it — and "" or the reason the file
    could not be read (then the store is None)."""
    path = project / TICKETS_STORE_CONFIG_REL
    try:
        # utf-8-sig: upstream's `read_text` strips a byte-order mark before parsing
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return "repo", ""
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return None, f"{type(e).__name__}: {e}"
    table = data.get("tickets", {})
    store = table.get("store", "repo") if isinstance(table, dict) else "repo"
    return (store if isinstance(store, str) and store else "repo"), ""


def _probe_fault(path: Path, kind: Literal["file", "dir"]) -> tuple[bool, str]:
    """Whether ``path`` is a ``kind`` entry, and "" or the stat fault that kept the
    probe from finding out. Absence (ENOENT/ENOTDIR and kin) is a plain false; any
    other OSError is reported, never raised and never folded into absence:
    ``Path.is_file``/``is_dir`` raise it on 3.11–3.13 and answer false on 3.14."""
    try:
        mode = path.stat().st_mode
    except OSError as e:
        if e.errno in _ABSENCE_ERRNOS or getattr(e, "winerror", None) in _ABSENCE_WINERRORS:
            return False, ""
        return False, f"{type(e).__name__}: {e}"
    except ValueError:
        return False, ""
    return (stat.S_ISREG(mode) if kind == "file" else stat.S_ISDIR(mode)), ""


def _probe_unreadable(check: str, rel: str, fault: str) -> Finding:
    return Finding(
        check,
        "problem",
        f"{rel} could not be checked ({fault}) — fix its permissions or the filesystem and re-run",
        {"path": rel, "error": fault},
    )


def _initiative_children(folder: Path) -> tuple[tuple[str, ...] | None, Path, str]:
    """Whether the initiative at ``folder`` is a parent initiative, read from its
    ``tickets.toml`` the way the script's ``is_parent`` reads it (an
    ``initiative`` key), without spawning the script: the child slugs (None for
    an initiative that is no parent, or has no ``tickets.toml`` yet), the file
    read, and "" or the fault that kept the read from answering."""
    try:
        path = ticketlayout.breakdown_dir(folder) / ticketlayout.BREAKDOWN
    except OSError as e:
        return None, folder / ticketlayout.TICKETS, f"{type(e).__name__}: {e}"
    present, fault = _probe_fault(path, "file")
    if fault or not present:
        return None, path, fault
    try:
        # utf-8-sig, as the script reads it: a BOM would hide the first table.
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:  # ValueError: UnicodeDecodeError, TOMLDecodeError
        return None, path, f"{type(e).__name__}: {e}"
    if "initiative" not in data:
        return None, path, ""
    rows: object = data["initiative"]
    if not isinstance(rows, list):
        return None, path, "`initiative` is not a list of `[[initiative]]` tables"
    children: list[str] = []
    for row in rows:  # pyright: ignore[reportUnknownVariableType]
        slug = (
            row.get("slug") if isinstance(row, dict) else None
        )  # pyright: ignore[reportUnknownMemberType]
        if not isinstance(slug, str):
            return None, path, "an `[[initiative]]` table has no text `slug`"
        children.append(slug)
    return tuple(children), path, ""


def _tickets_store_findings(
    paths: bmadconfig.ProjectPaths,
    isolation: str,
    extra_args_roles: Sequence[str],
    sandboxed_roles: Sequence[str] = (),
    *,
    chained: bool = False,
) -> list[Finding]:
    """The store-topology findings for the active initiative's folder (it exists):
    the classified layout (``tickets.store-topology``), or the refusal under the
    check :attr:`ticketstore.StoreRefusal.check` names, plus the
    ``tickets.store-sandbox`` warning when sessions write a shared store outside
    their cwd while a role's ``extra_args`` replace the profile's bypass flags or
    a role runs ``adapter.permission_mode = "sandboxed"``, whose sandbox confines
    writes to the working directory. ``chained``: ``paths`` are re-rooted on a
    child initiative of the active (parent) one, classified as a chained run
    (:func:`ticketstore.classify_store`), and every finding names the child."""
    result = ticketstore.assess_store(paths, isolation, chained=chained)
    if result is None:
        return []
    conflict = ticketstore.store_topology_conflict(result)
    detail: dict[str, object] = {
        "path": str(paths.initiative_folder),
        "repo_root": str(paths.repo_root),
        "isolation": isolation,
    }
    prefix = ""
    if chained:
        detail["initiative"] = paths.active_initiative
        prefix = f"child initiative {paths.active_initiative!r}: "
    if isinstance(result, ticketstore.StoreRefusal):
        assert conflict is not None
        return [
            Finding(result.check, "problem", prefix + conflict, {**detail, "refusal": result.code})
        ]
    findings = [
        Finding(
            "tickets.store-topology",
            "ok" if conflict is None else "problem",
            prefix + (conflict or f"ticket store {ticketstore.describe_topology(result)}"),
            {**detail, "topology": result.to_dict()},
        )
    ]
    outside_cwd = result.needs_redirect(isolation) or result.placement == "shared-outside"
    if outside_cwd and (extra_args_roles or sandboxed_roles):
        causes: list[str] = []
        if extra_args_roles:
            causes.append(
                f"`extra_args` for {', '.join(extra_args_roles)} replace the profile's "
                "sandbox-bypass flags (keep them in `extra_args`)"
            )
        if sandboxed_roles:
            causes.append(
                f'{", ".join(sandboxed_roles)} run permission_mode = "sandboxed", whose '
                'sandbox confines writes to the working directory (use "bypass" there)'
            )
        findings.append(
            Finding(
                "tickets.store-sandbox",
                "warning",
                f"{prefix}sessions write the shared ticket store {result.store_root} outside "
                f"their working directory, and {'; '.join(causes)} — a sandboxed CLI may "
                "refuse those writes",
                {
                    "store_root": str(result.store_root),
                    "roles": list(extra_args_roles),
                    "sandboxed_roles": list(sandboxed_roles),
                    **({"initiative": paths.active_initiative} if chained else {}),
                },
            )
        )
    return findings


def _tickets_parent_findings(
    paths: bmadconfig.ProjectPaths,
    children: Sequence[str],
    isolation: str,
    retrospective: str | None,
    extra_args_roles: Sequence[str],
    sandboxed_roles: Sequence[str],
) -> list[Finding]:
    """The findings for an active initiative that is a parent of ``children``.

    Refused (a ``tickets.initiative-parent`` problem) unless ``[scm] isolation``
    is ``"worktree"`` — sessions in the main checkout read the user config, which
    names the parent; only a worktree mount can name a child — and
    ``gates.retrospective`` is not ``"auto"``, whose session runs in the main
    checkout and reads the parent. Accepted, it is an ok line naming the children,
    followed by :func:`_tickets_store_findings` for each child that has a folder
    (``paths`` re-rooted on it, classified as chained); a child declared but not
    sliced yet has none and is skipped. A child slug that is no single folder
    name is refused, and a child folder that cannot be statted is a
    ``tickets.initiative-missing`` problem naming the error."""
    listed = ", ".join(children) or "none listed"
    detail: dict[str, object] = {
        "initiative": paths.active_initiative,
        "children": list(children),
        "isolation": isolation,
        "retrospective": retrospective,
    }
    causes: list[str] = []
    if isolation != "worktree":
        causes.append(
            f'`[scm] isolation = "{isolation}"` runs sessions in the main checkout, which '
            'reads the parent from the user config — set `isolation = "worktree"`'
        )
    if retrospective == "auto":
        causes.append(
            '`gates.retrospective = "auto"` runs its session in the main checkout, which '
            'reads the parent — set it to "notify" or "never"'
        )
    child_paths: list[bmadconfig.ProjectPaths] = []
    if not causes:
        for child in children:
            try:
                child_paths.append(paths.with_initiative(child))
            except ValueError:
                causes.append(f"child initiative {child!r} is not a single folder name")
    if causes:
        return [
            Finding(
                "tickets.initiative-parent",
                "problem",
                f"active initiative {paths.active_initiative!r} is a parent initiative "
                f"(children: {listed}) and {'; '.join(causes)} — or set `[core] "
                "active_initiative` to one child (ask the `bmad` skill to switch it)",
                detail,
            )
        ]
    store_findings: list[Finding] = []
    skipped: list[str] = []
    for child in child_paths:
        folder = child.initiative_folder
        assert folder is not None and child.active_initiative is not None  # with_initiative
        present, fault = _probe_fault(folder, "dir")
        if fault:
            store_findings.append(
                _probe_unreadable("tickets.initiative-missing", str(folder), fault)
            )
        elif not present:
            skipped.append(child.active_initiative)
        else:
            store_findings.extend(
                _tickets_store_findings(
                    child, isolation, extra_args_roles, sandboxed_roles, chained=True
                )
            )
    message = (
        f"active initiative {paths.active_initiative!r} is a parent initiative "
        f"(children: {listed}), accepted under worktree isolation"
    )
    if skipped:
        message += (
            f"; {', '.join(skipped)} {'has' if len(skipped) == 1 else 'have'} no folder "
            "yet (declared, not sliced) and the store checks skip "
            f"{'it' if len(skipped) == 1 else 'them'}"
        )
    return [
        Finding("tickets.initiative-parent", "ok", message, {**detail, "skipped": skipped}),
        *store_findings,
    ]


def tickets_parent_problems(
    paths: bmadconfig.ProjectPaths, isolation: str, retrospective: str | None
) -> list[Finding]:
    """The problems :func:`tickets_preflight` refuses a parent active initiative
    with (:func:`_tickets_parent_findings`: ``tickets.initiative-parent`` and the
    store of a child it refuses), or the fault that kept the parent read from
    answering — for a caller that does not run the whole preflight (the dry-run
    banner). Empty when the active initiative is no parent."""
    folder = paths.initiative_folder
    if paths.era != "v7" or folder is None or not paths.active_initiative:
        return []
    children, breakdown, fault = _initiative_children(folder)
    if fault:
        return [_probe_unreadable("tickets.initiative-parent", str(breakdown), fault)]
    if children is None:
        return []
    findings = _tickets_parent_findings(paths, children, isolation, retrospective, (), ())
    return [f for f in findings if f.severity == "problem"]


def tickets_preflight(
    paths: bmadconfig.ProjectPaths,
    trees: Sequence[SkillTree],
    *,
    probe_capability: bool,
    branch_per: str | None = None,
    isolation: str = "none",
    extra_args_roles: Sequence[str] = (),
    sandboxed_roles: Sequence[str] = (),
    retrospective: str | None = None,
) -> list[Finding]:
    """Tickets mode's project checks, as :class:`Finding` s (``paths`` is the
    paths loaded for tickets mode, ``trees`` the dev skill trees, ``branch_per``
    the policy's ``[scm] branch_per``; None skips its check; ``isolation`` the
    policy's ``[scm] isolation``; ``extra_args_roles`` the launch roles whose
    resolved adapter sets ``extra_args``; ``sandboxed_roles`` those whose
    ``permission_mode`` is not bypass; ``retrospective`` the policy's
    ``gates.retrospective``, None read as not ``"auto"``).

    Static checks, in order: the script (``tickets.script-missing``), the BMad
    config reader it imports (``tickets.config-utils-missing``), ``uv`` on PATH
    (``tickets.uv-missing``: bmad-build-auto runs the script through uv even when
    bmad-loop runs it directly), the active initiative (``tickets.initiative-unset``
    / ``tickets.initiative-missing``), a parent initiative
    (``tickets.initiative-parent``, :func:`_tickets_parent_findings`: refused
    unless ``isolation`` is ``"worktree"`` and ``retrospective`` is not
    ``"auto"``, else an ok line and the store topology of each child that has a
    folder), the store topology
    (:func:`_tickets_store_findings`: ``tickets.store-topology``,
    ``tickets.tree-untracked``, ``tickets.own-repo-isolation``,
    ``tickets.workspace-unsupported``, and the ``tickets.store-sandbox`` warning),
    a repo store (``tickets.store-not-repo``: tracker stores
    are refused), and a warning for ``branch_per = "run"``
    (``tickets.branch-per-run``: build-auto checks that the checked-out branch
    fits the ticket, and one branch for the whole run may not). ``tickets.era`` is
    the ok line that names what was found once the script is present.

    ``probe_capability`` runs the script's ``--help`` and checks every verb and
    ``mark`` status bmad-loop needs (``tickets.capability``). It executes the
    project's script, so ``validate`` passes it only under ``--probes``; without
    it ``tickets.capability-not-run`` says so. (``validate``'s ledger gate check,
    not this preflight, runs ``tickets.py next`` without ``--probes``, and only
    when an unlanded ledger entry declares a gate: ``cli._validate_hard_gates``.)"""
    project = paths.project
    findings: list[Finding] = []
    script_ok, script_fault = _probe_fault(project / TICKETS_SCRIPT_REL, "file")
    if script_fault:
        findings.append(
            _probe_unreadable("tickets.script-missing", TICKETS_SCRIPT_REL, script_fault)
        )
    elif not script_ok:
        findings.append(
            Finding(
                "tickets.script-missing",
                "problem",
                f"{TICKETS_SCRIPT_REL} not found — tickets mode drives the BMAD v7 ticket "
                "tree through it; install or update the BMad Method module (BMAD v7) "
                "with `bmad setup`",
                {"path": TICKETS_SCRIPT_REL},
            )
        )
    utils_ok, utils_fault = _probe_fault(project / RENDERER_CONFIG_UTILS_REL, "file")
    if utils_fault:
        findings.append(
            _probe_unreadable(
                "tickets.config-utils-missing", RENDERER_CONFIG_UTILS_REL, utils_fault
            )
        )
    elif not utils_ok:
        findings.append(
            Finding(
                "tickets.config-utils-missing",
                "problem",
                f"{RENDERER_CONFIG_UTILS_REL} not found — tickets.py reads the BMad config "
                "through it and exits with `cannot read the BMad config`; re-run "
                "`bmad setup`",
                {"path": RENDERER_CONFIG_UTILS_REL},
            )
        )
    if shutil.which("uv") is None:
        findings.append(
            Finding(
                "tickets.uv-missing",
                "problem",
                "uv not found on PATH — bmad-build-auto runs tickets.py with `uv run`; "
                "install uv (https://docs.astral.sh/uv/)",
                None,
            )
        )
    if paths.era == "v7":
        if not paths.active_initiative:
            findings.append(
                Finding(
                    "tickets.initiative-unset",
                    "problem",
                    "no `[core] active_initiative` is set — tickets mode runs the active "
                    "initiative's ticket tree; set one in "
                    f"{bmadconfig.V7_CENTRAL_LAYERS_REL[-1].as_posix()} (or ask the `bmad` "
                    "skill to switch it)",
                    {"output_folder": str(paths.output_folder)},
                )
            )
        else:
            folder = paths.initiative_folder
            folder_ok, folder_fault = (
                _probe_fault(folder, "dir") if folder is not None else (False, "")
            )
            if folder_fault:
                findings.append(
                    _probe_unreadable("tickets.initiative-missing", str(folder), folder_fault)
                )
            elif not folder_ok:
                findings.append(
                    Finding(
                        "tickets.initiative-missing",
                        "problem",
                        f"active initiative {paths.active_initiative!r} has no folder at "
                        f"{paths.initiative_folder} — create it with the `bmad-agent-po` "
                        "skill, or switch `[core] active_initiative` (the `bmad` skill "
                        "can switch it)",
                        {
                            "initiative": paths.active_initiative,
                            "path": str(paths.initiative_folder),
                        },
                    )
                )
            else:
                assert folder is not None  # folder_ok
                children, breakdown, parent_fault = _initiative_children(folder)
                if parent_fault:
                    findings.append(
                        _probe_unreadable("tickets.initiative-parent", str(breakdown), parent_fault)
                    )
                elif children is not None:
                    findings.extend(
                        _tickets_parent_findings(
                            paths,
                            children,
                            isolation,
                            retrospective,
                            extra_args_roles,
                            sandboxed_roles,
                        )
                    )
                else:
                    findings.extend(
                        _tickets_store_findings(paths, isolation, extra_args_roles, sandboxed_roles)
                    )
    store, store_error = _ticket_store(project)
    if store != "repo":
        findings.append(
            Finding(
                "tickets.store-not-repo",
                "problem",
                (
                    f"{TICKETS_STORE_CONFIG_REL} cannot be read ({store_error}), so the "
                    "ticket store is unknown — bmad-loop drives only a repo store"
                    if store is None
                    else f"the ticket store is {store!r} ({TICKETS_STORE_CONFIG_REL}): "
                    "tracker stores are not supported by bmad-loop — tickets mode needs "
                    '`store = "repo"`'
                ),
                {"path": TICKETS_STORE_CONFIG_REL, "store": store},
            )
        )
    if branch_per == "run":
        findings.append(
            Finding(
                "tickets.branch-per-run",
                "warning",
                '`[scm] branch_per = "run"` runs every ticket on one branch — '
                "bmad-build-auto checks that the checked-out branch fits the ticket "
                "it builds and HALTs when it judges it does not; "
                '`branch_per = "story"` gives each ticket its own branch',
                {"branch_per": branch_per},
            )
        )
    if not script_ok:
        return findings
    version = bmod_method_version(project, trees)
    findings.insert(
        0,
        Finding(
            "tickets.era",
            "ok",
            f"BMAD v7 ticket tree: {TICKETS_SCRIPT_REL} (method module "
            f"{version or 'version unknown'}), initiative "
            f"{paths.active_initiative or '(none)'}",
            {
                "era": paths.era,
                "script": TICKETS_SCRIPT_REL,
                "bmod_method_version": version,
                "initiative": paths.active_initiative,
            },
        ),
    )
    if not probe_capability:
        findings.append(
            Finding(
                "tickets.capability-not-run",
                "ok",
                "tickets.py capability not probed — it executes the project's script; "
                "pass --probes to run it",
                {"run": False},
            )
        )
        return findings
    try:
        cap = tickettree.TicketTree(project).capability()
    except tickettree.TicketsError as e:
        findings.append(
            Finding(
                "tickets.capability",
                "problem",
                f"tickets.py could not be probed: {e}",
                {"kind": e.kind},
            )
        )
        return findings
    missing = ticketmodel.capability_problems(cap)
    if missing:
        findings.append(
            Finding(
                "tickets.capability",
                "problem",
                f"{'; '.join(missing)} — update the BMad Method module",
                {"problems": missing},
            )
        )
    else:
        findings.append(
            Finding(
                "tickets.capability",
                "ok",
                f"tickets.py offers every command and status tickets mode needs "
                f"({', '.join(sorted(cap.verbs))})",
                {"verbs": sorted(cap.verbs), "statuses": sorted(cap.statuses)},
            )
        )
    return findings


# The one bundled skill a triage session dispatches (`/bmad-loop-sweep`). Named
# here so the triage-tree preflight (:func:`missing_sweep_skill`) and its callers
# spell it once; it is also a MODULE_SKILLS member, which is how `init` lays it down.
SWEEP_SKILL = "bmad-loop-sweep"
# `init --force-skills` rmtree's and re-copies every MODULE_SKILLS dir (`_copy_skills`),
# so the remediation says so rather than silently costing the operator local edits.
_SWEEP_REMEDIATION = (
    "run `bmad-loop init --force-skills` (it re-copies every bmad-loop-* skill in the "
    "tree, overwriting local edits)"
)


# Source checkout layout: src/bmad_loop/install.py -> <repo>/skills.
_CHECKOUT_SKILLS = Path(__file__).resolve().parent.parent.parent / "skills"


def skills_root() -> Traversable:
    """The root of the bundled ``MODULE_SKILLS`` dirs.

    The canonical skills live at the repo root (``skills/``) so the Vercel
    ``skills`` CLI discovers them; the wheel's ``force-include`` maps them to
    ``bmad_loop/data/skills``. An editable install never applies that mapping, so
    a source checkout falls back to its own ``skills/``. When neither exists the
    package path is returned unchanged, so the caller's read fails loudly on it."""
    bundled = resources.files("bmad_loop.data").joinpath("skills")
    if not bundled.is_dir() and _CHECKOUT_SKILLS.is_dir():
        return _CHECKOUT_SKILLS
    return bundled


def bundled_skill_files(skill: str) -> tuple[str, ...]:
    """The POSIX rels of every file the wheel bundles under ``skills/<skill>/``.

    Read from the installed package rather than restated as a literal, so a mode
    file added to the bundled skill is required by the preflight the moment it
    ships — a hand-kept list would silently stop checking it. Sorted and
    deterministic (the walk itself sorts)."""
    root = skills_root().joinpath(skill)
    return tuple(rel for rel, entry in _walk_traversable_files(root) if rel and _is_file(entry))


def missing_sweep_skill(project: Path, trees: Sequence[str]) -> list[Finding]:
    """Problems for the triage skill tree(s) a sweep dispatches ``/bmad-loop-sweep`` into.

    Triage is deliberately outside :data:`DEV_PRIMITIVE_ROLES` (see that comment):
    its whole prompt surface is :data:`SWEEP_SKILL`, which `bmad-loop init` lays
    down. That exclusion left the skill itself unchecked, so a deleted or partial
    copy stalled every triage session at ``Unknown command`` until timeout. For
    every distinct ``trees`` entry — callers pass the triage profile's tree only —
    confirm each file the wheel bundles for the skill (:func:`bundled_skill_files`)
    exists, via the fault-total :func:`_is_file`. Existence only: content is the
    operator's (a local edit to a mode file is theirs to make).

    Two check ids, one per condition: ``skills.sweep-missing`` (no skill directory
    at all) and ``skills.sweep-incomplete`` (present, but some bundled file absent —
    ``missing_files`` carries exactly the absent rels, as a list). Both share the
    single remediation, ``bmad-loop init --force-skills``. Empty list means OK."""
    required = bundled_skill_files(SWEEP_SKILL)
    problems: list[Finding] = []
    for tree in dict.fromkeys(trees):
        skill_dir = project / tree / SWEEP_SKILL
        missing = [rel for rel in required if not _is_file(skill_dir.joinpath(*rel.split("/")))]
        if not missing:
            continue
        detail: dict[str, object] = {"tree": tree, "skill": SWEEP_SKILL}
        if not _is_dir(skill_dir):
            problems.append(
                Finding(
                    "skills.sweep-missing",
                    "problem",
                    f"{tree}/{SWEEP_SKILL} not found — triage sessions would stall at an "
                    f"unknown /{SWEEP_SKILL}; {_SWEEP_REMEDIATION}",
                    detail,
                )
            )
            continue
        problems.append(
            Finding(
                "skills.sweep-incomplete",
                "problem",
                f"{tree}/{SWEEP_SKILL} is incomplete (missing {', '.join(missing)}: "
                f"deleted or partial, or laid down by an older bmad-loop release) — "
                f"triage sessions would stall at an unknown or broken /{SWEEP_SKILL}; "
                f"{_SWEEP_REMEDIATION}",
                {**detail, "missing_files": missing},
            )
        )
    return problems


def missing_base_skills(project: Path, trees: Sequence[SkillTree]) -> list[Finding]:
    """Problems for the upstream skills the orchestrator drives but doesn't bundle.

    The dev primitive (bmad-build-auto, or a complete pre-rename bmad-dev-auto) and
    the review layers its step-04 invokes inline are installed by the BMad Method
    module, not by `bmad-loop init`. Each must exist in every ``trees`` entry —
    callers pass the :data:`DEV_PRIMITIVE_ROLES` trees, since only a dev or review
    session ever dispatches one of these — and carry its marker files. Returns one
    :class:`Finding` per missing/incomplete skill; empty list means OK. Run as a
    preflight so a missing skill fails loudly with remediation instead of stalling
    as an `Unknown command` until the run times out.

    Not every finding is fatal: review layers that are conditional, ambiguously
    phrased, or configured by an unparseable override come back as ``warning``
    (see :func:`_review_findings`). **Callers must branch on severity** — treating
    a non-empty return as failure turns every advisory into a blocked run.

    The primitive is resolved per tree (:func:`resolve_dev_primitive`) before any
    marker check, so the markers are asserted against the skill this run would
    actually drive. That splits the failures three ways:

    - ``skills.base-incomplete`` — one resolved, but it is truncated.
    - ``skills.base-shim`` — nothing resolved, yet a legacy-named SKILL.md is there.
    - ``skills.base-missing`` — nothing at all under either name.

    A truncated *legacy* install is byte-for-byte the same shape as the shim (old
    SKILL.md, absent markers), so it lands on ``base-shim`` rather than
    ``base-incomplete``; nothing on disk can tell those two apart, so the message
    names both causes and the single remediation they share. What the ids DO
    separate is what a consumer can act on differently: resolved-but-truncated
    (reinstall that skill) vs nothing-usable-resolved (update the module).

    The review skills are read from the installed primitive itself
    (:func:`resolve_review_layers`) so the preflight requires what this project
    will really invoke: a tree whose configured layers call the merged
    ``bmad-review`` needs that skill and not the standalone hunters, and a tree on
    the pre-consolidation step-04 needs the two hunters it names. When the shape
    can't be read we fall back to the static catalog, with a present
    ``bmad-review`` satisfying the hunters. Everything is per tree, since a project
    can have a post-consolidation `.claude` tree and a pre-merge `.agents` one side
    by side — and, across the rename, a different primitive era in each.

    A ``skills.base-missing`` (or ``review-layer-missing``) for a scope with
    ``[skills] user_roots`` off notes a copy in one of that CLI's own user roots
    (:func:`_home_hint`), with its display path in ``detail["outside"]``. That is
    a hint, never a resolution: the run still refuses until the switch is set.

    ``skills.base-incomplete`` carries ``missing_markers`` as a list — the message
    joins it with ", " for the human line, which a consumer would otherwise have to
    split back apart on a separator the message is free to change.

    A resolved renderer stub is also checked at the project-global and
    skill-relative surfaces whose absence deterministically HALTs before the
    workflow can write its contract:

    - ``skills.dev-renderer``: a required project-relative renderer script-unit
      member is absent (``missing_scripts`` detail, per tree);
    - ``skills.dev-renderer-config``: the project-global required config is absent
      (emitted once even when multiple trees resolve a stub);
    - ``skills.dev-renderer-sources``: the skill-relative workflow entry or a
      declared snapshot source is absent (``missing_sources`` detail, per tree).

    These are independent of the ordinary marker check: a damaged primitive may
    need both remediations. All are content-gated on the installed SKILL.md, so an
    inline pre-renderer install sees byte-stable behavior.

    A ``trees`` entry may be a :class:`SkillScope`: every skill is then located
    through it (:func:`skill_locate.locate`), a copy outside the primary tree adds
    ``detail["root"]``, a missing skill searched in more than one place adds
    ``detail["searched"]``, and the user-root warnings of
    :func:`_user_root_findings` join the list. A plain string is a project-only
    scope and reports exactly what it always has.
    """
    problems: list[Finding] = []
    resolved_stub = False
    for scope in _scope_items(trees):
        tree = scope.tree
        found = _primitive_copy(project, scope)
        shim = _shim_copy(project, scope) if found is None else None
        if shim is not None:
            absent = [m for m in DEV_PRIMITIVE_MARKERS if not (shim.path / m).is_file()]
            problems.append(
                Finding(
                    "skills.base-shim",
                    "problem",
                    f"{shim.display} is unusable (missing "
                    f"{', '.join(absent)}) and {DEV_PRIMITIVE_NEW} is not installed — "
                    f"most likely the forwarding shim the BMad Method's rename left "
                    f"behind, otherwise a truncated install; update the bmm module. The "
                    f"shim's migration prompt is interactive and would HALT an unattended "
                    f"session without writing anything to disk",
                    {
                        "tree": tree,
                        "skill": DEV_PRIMITIVE_LEGACY,
                        "expected": DEV_PRIMITIVE_NEW,
                        "missing_markers": absent,
                        **_root_detail(shim),
                    },
                )
            )
        elif found is None:
            hint, outside = _home_hint(scope, DEV_PRIMITIVE_NEW)
            problems.append(
                Finding(
                    "skills.base-missing",
                    "problem",
                    f"{tree}/{DEV_PRIMITIVE_NEW} not found — the orchestrator drives this "
                    f"upstream dev primitive directly; it ships with {BMAD_FLOOR_TEXT}; "
                    f"install or update bmm (on v7, method) in this project "
                    f"(older installs name it {DEV_PRIMITIVE_LEGACY}){hint}",
                    {
                        "tree": tree,
                        "skill": DEV_PRIMITIVE_NEW,
                        **outside,
                        **_searched_detail(scope),
                    },
                )
            )
        else:
            resolved, skill_dir, rel, root = (
                found.name,
                found.path,
                found.display,
                _root_detail(found),
            )
            absent = [m for m in DEV_PRIMITIVE_MARKERS if not (skill_dir / m).is_file()]
            if absent:
                problems.append(
                    Finding(
                        "skills.base-incomplete",
                        "problem",
                        f"{rel} is incomplete (missing "
                        f"{', '.join(absent)}) — reinstall it from the bmm module",
                        {"tree": tree, "skill": resolved, "missing_markers": absent, **root},
                    )
                )
            if _is_renderer_stub(skill_dir):
                resolved_stub = True
                absent_scripts = [
                    rel
                    for rel in RENDERER_SCRIPT_UNIT_REL
                    if _renderer_unit_required(project, rel) and not (project / rel).is_file()
                ]
                if absent_scripts:
                    problems.append(
                        Finding(
                            "skills.dev-renderer",
                            "problem",
                            f"{rel}/SKILL.md renders via "
                            f"{RENDERER_SCRIPT_MARKER} but the renderer script unit is "
                            f"incomplete (missing {', '.join(absent_scripts)}) — the "
                            "session would HALT without writing a spec; reinstall the "
                            "BMad Method (bmm) module",
                            {
                                "tree": tree,
                                "skill": resolved,
                                "missing_scripts": absent_scripts,
                                **root,
                            },
                        )
                    )
            absent_sources = _absent_renderer_sources(skill_dir)
            if absent_sources:
                problems.append(
                    Finding(
                        "skills.dev-renderer-sources",
                        "problem",
                        f"{rel} renders via {RENDERER_SCRIPT_MARKER} but its "
                        f"render sources are incomplete (unresolved: "
                        f"{', '.join(absent_sources)}) — the session would HALT without "
                        "writing a spec; reinstall the BMad Method (bmm) module",
                        {
                            "tree": tree,
                            "skill": resolved,
                            "missing_sources": absent_sources,
                            **root,
                        },
                    )
                )
        problems.extend(_review_findings(project, scope))
        problems.extend(_user_root_findings(project, scope, found))
    if resolved_stub and not (project / CENTRAL_CONFIG_REL).is_file():
        problems.append(
            Finding(
                "skills.dev-renderer-config",
                "problem",
                f"the dev primitive renders via {RENDERER_SCRIPT_MARKER} but "
                f"{CENTRAL_CONFIG_REL} is missing — the renderer requires that layer "
                "and would HALT without writing a spec; reinstall the BMad Method "
                "(bmm) module",
                {"config": CENTRAL_CONFIG_REL},
            )
        )
    return problems


RENDER_PROBE_CHECK = "skills.dev-render-probe"
# Wall-clock budget for one render. The stub's launcher is typically
# `uv run --no-cache`, which fetches the renderer's inline-script deps on every
# probe (so the probe needs network access) before rendering.
RENDER_PROBE_TIMEOUT_S = 120.0
# The two placeholders a renderer stub's command names; the session substitutes
# the absolute project root and skill dir for them before running it.
RENDER_PROJECT_ROOT_PLACEHOLDER = "{project-root}"
RENDER_SKILL_ROOT_PLACEHOLDER = "{skill-root}"
# render_skill.py's stdout contract (`main()`): success prints the entry to follow
# at rc 0; every handled failure prints one HALT line at rc 1.
_RENDER_OK_PREFIX = "read and follow "
_RENDER_HALT_PREFIX = "HALT: "
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def dev_renderer_probe(project: Path, trees: Sequence[SkillTree]) -> list[Finding]:
    """Execute each renderer stub's own render command in a throwaway copy.

    The ``skills.dev-renderer*`` checks in :func:`missing_base_skills` prove the
    renderer's files exist; they cannot see a render that HALTs on a missing or
    ambiguous config value, a bad ``customize.toml``, an import error or a launcher
    that fails. Those surface in a run only as a result-less dev session. This probe
    answers the session's first question — does the stub's render command succeed —
    before a session is spent on it. One ``skills.dev-render-probe`` finding per
    deduplicated tree whose dev primitive resolves to a renderer stub (``detail``
    carries ``tree`` and ``skill``); when none does, a single ``ok`` saying there is
    nothing to render (``detail["trees"]``).

    Contract:

    - The command is the first line inside a fenced code block of the stub's
      SKILL.md that names ``render_skill.py``, split with :func:`shlex.split`
      (posix). ``{project-root}`` / ``{skill-root}`` are replaced per argv element
      with the temp project root / temp skill dir. No such line, a line that does
      not split, or one missing either placeholder is a problem — never a
      hand-built fallback argv, which would test a command no session runs. No
      ``--set`` is appended: the engine's dev prompt names no route or review.
    - The render runs in a :class:`tempfile.TemporaryDirectory` holding a copy of
      ``<project>/_bmad/`` (minus its top-level ``render/``, per
      :data:`BMAD_SEED_EXCLUDES`) and of ``<project>/<tree>/<skill>``, with that
      temp dir as cwd. Render failures are path-independent, so the copy answers
      the session's question while ``validate`` stays a non-writer: the project,
      including ``_bmad/render/``, is never touched, and the temp dir is removed.
    - rc 0 plus a stdout line starting ``read and follow `` is ``ok``; a stdout
      ``HALT: `` line is a problem carrying the halt text (``detail["halt"]``);
      anything else (e.g. a bare traceback) is a problem naming the rc and the last
      stderr/stdout line. A launcher (argv[0]) absent from PATH, a spawn
      ``OSError``, a timeout (:data:`RENDER_PROBE_TIMEOUT_S`) and a staging
      ``OSError`` are each a problem.
    - Every message and detail maps the temp root back to the project path.

    Never raises: ``validate`` has no error path of its own, its rc is purely the
    verdict (see :func:`bmad_loop.probe.binary_runs`).

    Opt-in (``validate --render-probe``) because it executes project-controlled
    content — the stub's argv and ``render_skill.py``, the same content a run
    executes. Plain ``validate`` must stay non-executing for a fresh clone, as the
    provenance note on the ``adapter.binary`` probe in ``cmd_validate`` records.
    No coding CLI is launched and no prompt is sent.

    The stub is the copy each tree's scope locates; a user-root copy is staged from
    its own folder into the temp root's primary-tree position (``detail["root"]``
    names where it came from).
    """
    scopes = list(_scope_items(trees))
    unique = list(dict.fromkeys(scope.tree for scope in scopes))
    findings: list[Finding] = []
    for scope in scopes:
        found = _primitive_copy(project, scope)
        if found is None or not _is_renderer_stub(found.path):
            continue
        findings.append(_probe_render(project, scope.tree, found.name, source=found))
    if not findings:
        findings.append(
            Finding(
                RENDER_PROBE_CHECK,
                "ok",
                "no dev tree resolves a renderer stub — nothing to render",
                {"trees": unique},
            )
        )
    return findings


def _render_command_line(skill_md: str) -> str | None:
    """The first line inside a fenced code block that names the renderer script."""
    fence: str | None = None
    for line in skill_md.splitlines():
        if fence is None:
            opened = _FENCE_OPEN_RE.match(line)
            if opened is not None:
                fence = opened.group(1)
            continue
        stripped = line.strip()
        if len(stripped) >= len(fence) and set(stripped) == {fence[0]}:
            fence = None
            continue
        if RENDERER_SCRIPT_MARKER in line:
            return stripped
    return None


def _render_path_unmapper(tmp_root: Path, project: Path) -> Callable[[str], str]:
    """A ``str -> str`` that rewrites the temp root (every spelling) to the project."""
    forms = {tmp_root}
    try:
        forms.add(tmp_root.resolve())
    except (OSError, RuntimeError):
        pass
    pairs: dict[str, str] = {}
    for form in forms:
        pairs[str(form)] = str(project)
        pairs[form.as_posix()] = project.as_posix()
    ordered = sorted(pairs.items(), key=lambda pair: len(pair[0]), reverse=True)

    def unmap(text: str) -> str:
        for src, dst in ordered:
            text = text.replace(src, dst)
        return text

    return unmap


def _stage_render_copy(project: Path, skill_dir: Path, root: Path, tmp_skill: Path) -> None:
    """Copy ``_bmad/`` (minus top-level ``render/``) and the skill dir under ``root``.

    An absent ``_bmad/`` is not staged: the render then fails exactly as the
    session's would, and the presence checks already name the missing files.
    """
    bmad_src = project / BMAD_DIR
    if bmad_src.is_dir():
        top = os.fspath(bmad_src)

        def ignore(directory: str, names: list[str]) -> list[str]:
            if directory != top:
                return []
            return [name for name in names if name in BMAD_SEED_EXCLUDES]

        shutil.copytree(bmad_src, root / BMAD_DIR, symlinks=True, ignore=ignore)
    tmp_skill.parent.mkdir(parents=True, exist_ok=True)
    # dirs_exist_ok: a skill tree under `_bmad/` was already copied with it.
    shutil.copytree(skill_dir, tmp_skill, symlinks=True, dirs_exist_ok=True)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _probe_render(
    project: Path, tree: str, skill: str, *, source: Located | None = None
) -> Finding:
    """One tree's render verdict; see :func:`dev_renderer_probe` for the contract.
    ``source`` is the located copy to probe (default: ``<tree>/<skill>``)."""
    rel = source.display if source is not None else f"{tree}/{skill}"
    detail: dict[str, Any] = {"tree": tree, "skill": skill, **_root_detail(source)}

    def problem(message: str) -> Finding:
        return _render_problem(detail, message)

    skill_dir = source.path if source is not None else project / tree / skill
    unparsed = f"{rel}/SKILL.md: the render command could not be parsed"
    try:
        skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return problem(f"{unparsed} ({exc}); nothing was executed")
    line = _render_command_line(skill_md)
    if line is None:
        return problem(
            f"{unparsed} (no fenced code line names {RENDERER_SCRIPT_MARKER}); nothing was executed"
        )
    detail["command"] = line
    try:
        template = shlex.split(line, posix=True)
    except ValueError as exc:
        return problem(f"{unparsed} ({exc}): {line}; nothing was executed")
    absent = [
        token
        for token in (RENDER_PROJECT_ROOT_PLACEHOLDER, RENDER_SKILL_ROOT_PLACEHOLDER)
        if not any(token in arg for arg in template)
    ]
    if absent:
        return problem(
            f"{unparsed} (it does not name {' or '.join(absent)}): {line}; nothing was executed"
        )
    try:
        with tempfile.TemporaryDirectory(
            prefix="bmad-loop-render-probe-", ignore_cleanup_errors=True
        ) as tmp:
            return _render_in(project, Path(tmp), template, detail, source=skill_dir, rel=rel)
    except OSError as exc:
        return problem(f"{rel}: could not create a throwaway render directory ({exc})")


def _render_problem(detail: Mapping[str, Any], message: str, **extra: Any) -> Finding:
    return Finding(RENDER_PROBE_CHECK, "problem", message, {**detail, **extra})


def _render_in(
    project: Path,
    root: Path,
    template: Sequence[str],
    detail: Mapping[str, Any],
    *,
    source: Path | None = None,
    rel: str | None = None,
) -> Finding:
    """Stage the copy under ``root``, run the substituted command there, classify it.

    ``source`` is the skill folder staged (default ``<project>/<tree>/<skill>``); it
    always lands at ``<root>/<tree>/<skill>``, and ``rel`` is how messages name it."""
    tree, skill = str(detail["tree"]), str(detail["skill"])
    rel = rel if rel is not None else f"{tree}/{skill}"

    def problem(message: str, **extra: Any) -> Finding:
        return _render_problem(detail, message, **extra)

    unmap = _render_path_unmapper(root, project)
    tmp_skill = root / tree / skill
    try:
        _stage_render_copy(
            project, source if source is not None else project / tree / skill, root, tmp_skill
        )
    except OSError as exc:
        return problem(f"{rel}: could not stage the throwaway render copy ({unmap(str(exc))})")
    argv = [
        arg.replace(RENDER_PROJECT_ROOT_PLACEHOLDER, str(root)).replace(
            RENDER_SKILL_ROOT_PLACEHOLDER, str(tmp_skill)
        )
        for arg in template
    ]
    try:
        launcher = shutil.which(argv[0])
    except ValueError as exc:  # e.g. a NUL byte read from SKILL.md
        return problem(f"{rel}: render launcher {unmap(argv[0])!r} is unusable ({exc})")
    if launcher is None:
        searched = os.environ.get("PATH", "")
        shown = unmap(argv[0])
        return problem(
            f"{rel}: render launcher {shown!r} not found on PATH ({searched}) — a dev "
            "session could not run the render command either",
            launcher=shown,
            path=searched,
        )
    try:
        # Popen + tree kill, not subprocess.run(timeout=): run kills only the direct
        # child, orphaning `uv run`'s renderer grandchild (POSIX) or blocking its
        # post-kill drain on the pipes that grandchild still holds (Windows).
        proc = subprocess.Popen(
            [launcher, *argv[1:]],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return problem(f"{rel}: render command could not be launched ({unmap(str(exc))})")
    try:
        raw_out, raw_err = proc.communicate(timeout=RENDER_PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessHostError, OSError):
            childrun.kill_tree(proc)
        # Bounded drain: a straggler the tree kill could not reach may hold the pipes.
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=childrun.DRAIN_S)
        return problem(
            f"{rel}: render command did not finish within {RENDER_PROBE_TIMEOUT_S:g}s",
            timeout_s=RENDER_PROBE_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        with contextlib.suppress(ProcessHostError, OSError):
            childrun.kill_tree(proc)
        return problem(f"{rel}: render command output could not be read ({unmap(str(exc))})")
    stdout = unmap(raw_out or "")
    stderr = unmap(raw_err or "")
    out_lines = stdout.splitlines()
    halt = next((ln for ln in out_lines if ln.startswith(_RENDER_HALT_PREFIX)), None)
    if halt is not None:
        text = halt[len(_RENDER_HALT_PREFIX) :].strip()
        return problem(
            f"{rel}: render HALTs: {text} — a dev session would stop here without writing a spec",
            rc=proc.returncode,
            halt=text,
        )
    entry = next((ln for ln in out_lines if ln.startswith(_RENDER_OK_PREFIX)), None)
    if proc.returncode == 0 and entry is not None:
        return Finding(
            RENDER_PROBE_CHECK,
            "ok",
            f"{rel} renders cleanly (render command run in a throwaway copy; project untouched)",
            {**detail, "rc": proc.returncode},
        )
    last = _last_line(stderr) or _last_line(stdout) or "(no output)"
    return problem(
        f"{rel}: render failed with rc {proc.returncode} and no HALT line (last output: "
        f"{last}) — a dev session would stop without writing a spec",
        rc=proc.returncode,
        last_line=last,
    )


def dev_primitive_warnings(project: Path, trees: Sequence[SkillTree]) -> list[Finding]:
    """Advisory findings about a resolved dev primitive — validate-only, never a gate.

    One condition, and it is genuinely survivable — which is what keeps it out of
    :func:`missing_base_skills`:

    - ``skills.customize-legacy``: at least one tree resolved to the NEW name while a
      customization override still sits under the OLD one with no counterpart, i.e.
      the rename silently orphaned it. Emitted once per project (the override files
      are project-global, not per tree). The session still runs; it just runs
      unstyled, so naming it is an operator heads-up rather than a gate.

    ⚠️ The remediation is COPY, not rename, whenever another active tree still
    resolves to the legacy primitive. A project can sit mid-upgrade with a different
    era in each tree (`.claude/skills` on the new name, `.agents/skills` still on a
    marker-complete old one), and each tree resolves its overrides under its OWN
    era — so the legacy file is orphaned for the new tree and LIVE for the legacy
    one. Telling that operator to rename it moves the customization from one tree to
    the other instead of fixing anything. Suppressing the finding instead would be
    the opposite error: the new tree really is running unstyled, which is precisely
    the silent degradation this warning exists to surface.

    Deliberately a warning and not a problem. :func:`missing_base_skills` feeds a
    gate with no severity filter and no ``--force``: a false FAIL there pauses every
    run behind a remediation nobody can apply, so on these checks a false green is
    the safe direction. The orphaned file's layers really are inert for a new-era
    tree — upstream's resolver keys on the skill dir — so the honest response is to
    say so and name the rename, not to block.

    Returns [] when nothing resolves — :func:`missing_base_skills` owns that story.
    """
    findings: list[Finding] = []
    resolved = {scope: resolve_dev_primitive(project, scope) for scope in _scope_items(trees)}
    new_trees = list(
        dict.fromkeys(scope.tree for scope, name in resolved.items() if name == DEV_PRIMITIVE_NEW)
    )
    legacy_trees = list(
        dict.fromkeys(
            scope.tree for scope, name in resolved.items() if name == DEV_PRIMITIVE_LEGACY
        )
    )
    if new_trees:
        orphaned = [
            (CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_LEGACY}{suffix}").as_posix()
            for suffix in (".toml", ".user.toml")
            if (project / CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_LEGACY}{suffix}").is_file()
            and not (project / CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_NEW}{suffix}").is_file()
        ]
        if orphaned and legacy_trees:
            # Mixed-era project: the file is live for the legacy tree, so name the
            # tree it still styles and say copy. `legacy_trees` rides in `detail`
            # only on this branch, keeping the all-new detail dict unchanged.
            findings.append(
                Finding(
                    "skills.customize-legacy",
                    "warning",
                    f"{', '.join(orphaned)} does not apply in "
                    f"{', '.join(new_trees)} (resolved {DEV_PRIMITIVE_NEW}) but still "
                    f"applies in {', '.join(legacy_trees)} — COPY the override file(s) "
                    f"to the {DEV_PRIMITIVE_NEW} name; renaming would drop the "
                    f"customization from {', '.join(legacy_trees)}",
                    {
                        "files": orphaned,
                        "skill": DEV_PRIMITIVE_NEW,
                        "legacy_trees": legacy_trees,
                    },
                )
            )
        elif orphaned:
            findings.append(
                Finding(
                    "skills.customize-legacy",
                    "warning",
                    f"{', '.join(orphaned)} no longer applies — the dev primitive is now "
                    f"{DEV_PRIMITIVE_NEW}; rename the override file(s) to match",
                    {"files": orphaned, "skill": DEV_PRIMITIVE_NEW},
                )
            )
    return findings


def _home_hint(scope: SkillScope, name: str) -> tuple[str, dict[str, str]]:
    """The message suffix and ``outside`` detail entry for a skill the project lacks
    but one of the scope's own user roots holds while ``[skills] user_roots`` is
    off (:func:`skill_locate.home_copy`), or ``("", {})``. Only the roots the CLI
    itself loads are probed, and with the switch on there is nothing to hint: a
    user copy would have resolved."""
    if scope.resolve_user:
        return "", {}
    found = skill_locate.home_copy(scope, name)
    if found is None:
        return "", {}
    return (
        f"; a copy exists at {found.display}, which this CLI loads — set "
        f"`[skills] user_roots = true` in .bmad-loop/policy.toml to use it, or install "
        f"it per project (`npx skills add` without -g)",
        {"outside": found.display},
    )


def _where_clause(layer_ids: Sequence[str]) -> str:
    """How a finding's message names the layers that reach for a skill."""
    if len(layer_ids) > 1:
        return f"review layers {', '.join(layer_ids)} invoke"
    if layer_ids:
        return f"review layer {layer_ids[0]} invokes"
    return "review step invokes"


def _review_findings(project: Path, tree: SkillTree) -> list[Finding]:
    """Findings for the review skills this tree's dev primitive invokes.

    Problems block; warnings never do. A skill is only a problem when the
    installed config says this run WILL invoke it — anything conditional or
    ambiguous warns instead, because a false FAIL here is #260 all over again.
    Callers must therefore honour severity rather than treating any finding as
    fatal.

    The primitive's name is resolved here for the MESSAGES — which tell an operator
    which skill dir and which override file to go and fix, so a hardcoded era would
    send them to a path that does not exist on a renamed project. The static-catalog
    fallback below has no :class:`ReviewResolution` to carry the name, so this
    resolves independently rather than widening that tuple.

    A tree whose primitive does not resolve gets NO review finding: the reviewers
    derive from the primitive, :func:`missing_base_skills` already reports that root
    cause, and the static fallback would otherwise demand the long-deleted hunters on
    top of it.

    Every skill is located through ``tree``'s scope, as in :func:`missing_base_skills`.
    """
    scope = as_scope(tree)
    found = _primitive_copy(project, scope)
    if found is None:
        return []
    primitive, primitive_rel, root = found.name, found.display, _root_detail(found)
    tree_name = scope.tree

    def present(skill: str) -> bool:
        return skill_locate.locate(project, scope, skill) is not None

    resolved = resolve_review_layers(project, scope)
    if resolved is None:
        # Unknown shape: keep the long-standing static requirement, which both real
        # topologies satisfy — the two hunters, or the merged reviewer instead.
        if present(MERGED_REVIEW_SKILL):
            return []
        fallback: list[Finding] = []
        for skill in sorted(_REVIEW_LAYER_SKILLS):
            if present(skill):
                continue
            hint, outside = _home_hint(scope, skill)
            fallback.append(
                Finding(
                    "skills.base-missing",
                    "problem",
                    f"{tree_name}/{skill} not found — this review layer ships with "
                    f"{BMAD_FLOOR_TEXT}, as does the consolidated {MERGED_REVIEW_SKILL} "
                    f"skill that supersedes it in newer releases; install "
                    f"{REVIEW_FLOOR_TEXT} in this project{hint}",
                    {"tree": tree_name, "skill": skill, **outside, **_searched_detail(scope)},
                )
            )
        return fallback
    findings: list[Finding] = []
    for rel in resolved.unreadable:
        # v7 renders the primitive through `render_skill.py`, whose strict loader
        # raises on this file, so no dev run starts; the layer-era resolver skipped it.
        v7 = bool(resolved.lens_sets)
        consequence = (
            "BMAD v7 refuses to render the dev skill with it, so every dev run fails to start"
            if v7
            else "this project's review layers resolve without it"
        )
        findings.append(
            Finding(
                "skills.customize-unreadable",
                "problem" if v7 else "warning",
                f"{rel} could not be read as a customize override (invalid TOML, or an "
                f"array entry whose `id`/`code` is not a non-empty string) — "
                f"{consequence}; fix the file or remove it",
                {"tree": tree_name, "file": rel},
            )
        )
    override_rel = _customize_overrides(primitive)[0].as_posix()
    selection = resolved.selection
    if resolved.lens_sets and selection is not None and selection not in REVIEW_SELECTIONS:
        findings.append(
            Finding(
                "skills.review-selection-invalid",
                "problem",
                f"{primitive_rel} resolves workflow.review = {selection!r} — its "
                f"workflow HALTs every dev run on any value but "
                f"{', '.join(REVIEW_SELECTIONS)}; fix `review` in {override_rel} or in "
                f"the skill's customize.toml",
                {"tree": tree_name, "source": resolved.source, "selection": selection, **root},
            )
        )
    if resolved.lens_sets:
        # `quick`/`thorough` launch only their own set, so an enabled lens in the other
        # one cannot serve the run; `auto` may route to either, so it needs just one.
        # An unset selection is left to the run: whether it HALTs is undecidable here.
        if selection in LENS_SETS:
            checked: tuple[str, ...] = (selection,)
        else:
            checked = resolved.lens_sets
        if (
            selection is not None
            and selection != "none"
            and not any(name in resolved.active_sets for name in checked)
        ):
            tables = " / ".join(f"[[workflow.{LENS_SETS[n]}]]" for n in checked)
            findings.append(
                Finding(
                    "skills.review-layers-empty",
                    "problem",
                    f"{primitive_rel} has no enabled review lens (every `instruction` "
                    f"in {tables} is empty or absent) while workflow.review is "
                    f"{selection!r} — every dev run would HALT with no lens to launch; "
                    f're-enable a lens in {override_rel}, or set review = "none" there',
                    {"tree": tree_name, "source": resolved.source, **root},
                )
            )
    elif resolved.layer_driven and not resolved.active_layers:
        findings.append(
            Finding(
                "skills.review-layers-empty",
                "problem",
                f"{primitive_rel} has no enabled review layer (every "
                f"`instruction` is empty) — every dev run would HALT blocked with "
                f"'no active review layers'; re-enable a layer in "
                f"{override_rel}",
                {"tree": tree_name, "source": resolved.source, **root},
            )
        )
    for skill, layer_ids in sorted(resolved.required.items()):
        if present(skill):
            continue
        hint, outside = _home_hint(scope, skill)
        findings.append(
            Finding(
                "skills.review-layer-missing",
                "problem",
                f"{tree_name}/{skill} not found — {primitive_rel}'s "
                f"{_where_clause(layer_ids)} it ({resolved.source}), so every dev run's "
                f"review would fail; install {REVIEW_FLOOR_TEXT} so this project's "
                f"review layers resolve{hint}",
                {
                    "tree": tree_name,
                    "skill": skill,
                    "layers": list(layer_ids),
                    "source": resolved.source,
                    **outside,
                    **_searched_detail(scope),
                },
            )
        )
    for skill, layer_ids in sorted(resolved.advisory.items()):
        if present(skill):
            continue
        findings.append(
            Finding(
                "skills.review-layer-unresolved",
                "warning",
                f"{tree_name}/{skill} not found — {primitive_rel}'s "
                f"{_where_clause(layer_ids)} it conditionally, or names it in prose this "
                f"check cannot confirm is a handoff ({resolved.source}); install it if "
                f"that layer is meant to run",
                {
                    "tree": tree_name,
                    "skill": skill,
                    "layers": list(layer_ids),
                    "source": resolved.source,
                },
            )
        )
    return findings


def _review_skill_names(project: Path, scope: SkillScope) -> tuple[str, ...]:
    """Every review skill ``scope``'s dev primitive may invoke: the read review
    shape's skills, else the static merged-or-standalone fallback the preflight and
    the worktree gate apply to a shape that cannot be read."""
    review = resolve_review_layers(project, scope)
    if review is not None:
        return review.skills()
    return _fallback_review_skill_names(project, scope)


def _fallback_review_skill_names(project: Path, scope: SkillScope) -> tuple[str, ...]:
    """The static review requirement for a review shape that cannot be read: the
    merged reviewer when it resolves, else the standalone hunters."""
    if skill_locate.locate(project, scope, MERGED_REVIEW_SKILL) is not None:
        return (MERGED_REVIEW_SKILL,)
    return tuple(sorted(_REVIEW_LAYER_SKILLS))


def required_review_skill_names(project: Path, tree: SkillTree) -> tuple[str, ...]:
    """The review skills ``tree``'s dev primitive WILL invoke: the ones whose
    absence fails the run preflight (the problem-severity rows of
    :func:`_review_findings`). That is the read shape's ``required`` skills, else
    the static fallback for a shape that cannot be read. ``advisory`` skills are
    left out, because a gated layer may never run and preflight only warns about
    them."""
    scope = as_scope(tree)
    review = resolve_review_layers(project, scope)
    if review is not None:
        return tuple(review.required)
    return _fallback_review_skill_names(project, scope)


USER_SHADOW_CHECK = "skills.user-shadow"
USER_ROOT_UNAVAILABLE_CHECK = "skills.user-root-unavailable"
USER_ROOT_VERSION_SKEW_CHECK = "skills.user-root-version-skew"
SKILL_ROOT_CHECK = "skills.root"

_UNAVAILABLE_REASONS = {
    "no-home": "the home directory cannot be determined",
    "unreadable": "it cannot be read",
}


def _unavailable_text(reason: str) -> str:
    if reason.startswith("env:"):
        return f"{reason[4:]} is set, so the CLI does not read it"
    return _UNAVAILABLE_REASONS.get(reason, reason)


def _user_root_findings(project: Path, scope: SkillScope, found: Located | None) -> list[Finding]:
    """The user-root warnings for one scope; empty for a scope without user roots
    (every plain tree string).

    - ``skills.user-shadow``: a skill the run drives sits in both a project tree
      and a user root and the CLI may run the user copy instead of the one the
      checks read (:func:`skill_locate.shadow`) — ``user`` precedence with the
      switch off, ``unordered`` precedence whatever the switch.
    - ``skills.user-root-unavailable`` (switch on only): a declared root that can
      never resolve — a disabler variable is set, the home is unknown, or the
      folder cannot be read.
    - ``skills.user-root-version-skew``: a user root's and a project tree's
      ``bmod-method/bmod.toml`` name different BMAD-METHOD versions, so skills
      from two installs may mix in one session.
    """
    if not scope.user_roots:
        return []
    tree = scope.tree
    findings: list[Finding] = []
    names = (found.name, *_review_skill_names(project, scope)) if found is not None else ()
    for name in dict.fromkeys(names):
        clash = skill_locate.shadow(project, scope, name)
        if clash is None:
            continue
        checked, other = clash.checked.display, clash.other.display
        if clash.kind == "overrides":
            message = (
                f"{other} overrides {checked}: this CLI loads the personal copy over the "
                f"project's, but the checks read the project copy — remove {other}, or set "
                f"`[skills] user_roots = true` in .bmad-loop/policy.toml so the checks read "
                f"the copy that runs"
            )
        else:
            message = (
                f"{checked} and {other} both load, in no order this CLI states — the checks "
                f"read the project copy; remove one of them so a session cannot run the other"
            )
        findings.append(
            Finding(
                USER_SHADOW_CHECK,
                "warning",
                message,
                {
                    "tree": tree,
                    "skill": name,
                    "checked": checked,
                    "other": other,
                    "precedence": scope.precedence,
                    "kind": clash.kind,
                },
            )
        )
    if scope.resolve_user:
        for root in scope.user_roots:
            if not root.unavailable:
                continue
            findings.append(
                Finding(
                    USER_ROOT_UNAVAILABLE_CHECK,
                    "warning",
                    f"user skill root {root.spelling} is unavailable "
                    f"({_unavailable_text(root.unavailable)}) — skills installed there are "
                    f"not used for {tree}",
                    {"tree": tree, "root": root.spelling, "reason": root.unavailable},
                )
            )
    project_version = next(
        (
            v
            for t in scope.project_trees()
            if (v := _bmod_version(project / t / BMOD_METHOD_MANIFEST)) is not None
        ),
        None,
    )
    user_found = next(
        (
            (root.spelling, v)
            for root in scope.user_roots
            if not root.unavailable
            and root.path is not None
            and (v := _bmod_version(root.path / BMOD_METHOD_MANIFEST)) is not None
        ),
        None,
    )
    if project_version is not None and user_found is not None and user_found[1] != project_version:
        user_root, user_version = user_found
        findings.append(
            Finding(
                USER_ROOT_VERSION_SKEW_CHECK,
                "warning",
                f"{user_root}/{BMOD_METHOD_SKILL} is BMAD-METHOD {user_version} but "
                f"{tree}/{BMOD_METHOD_SKILL} is {project_version} — a session may mix skills "
                f"from the two installs; update the older one",
                {
                    "tree": tree,
                    "root": user_root,
                    "user_version": user_version,
                    "project_version": project_version,
                },
            )
        )
    return findings


def session_skill_candidates(
    project: Path, scope: SkillTree, prompt_skill: str = ""
) -> tuple[str, ...]:
    """Every skill a session of ``scope``'s CLI may load: ``prompt_skill`` (the
    skill its prompt names, when it names one), the :data:`BASE_SKILLS` catalog and
    the review skills the installed primitive invokes."""
    review = resolve_review_layers(project, scope)
    return tuple(
        dict.fromkeys(
            (
                *((prompt_skill,) if prompt_skill else ()),
                *BASE_SKILLS,
                *(review.skills() if review is not None else ()),
            )
        )
    )


# A skill id read from a user root's module record names a folder under that root;
# anything but a plain name (a separator, `..`, a glob) is not one.
_SKILL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _module_skill_ids(root: Path) -> list[str]:
    """Every id listed by ``[bmod] skills`` in ``root``'s ``bmod-*/bmod.toml``
    module records, in folder order. An unreadable root or record lists nothing."""
    try:
        manifests = sorted(root.glob("bmod-*/bmod.toml"))
    except OSError:
        return []
    ids: list[str] = []
    for manifest in manifests:
        data = _read_toml(manifest)
        bmod = data.get("bmod") if data is not None else None
        listed = bmod.get("skills") if isinstance(bmod, dict) else None
        if isinstance(listed, list):
            ids += [
                skill
                for skill in listed
                if isinstance(skill, str) and _SKILL_ID_RE.fullmatch(skill) and ".." not in skill
            ]
    return ids


def user_root_skill_ids(project: Path, scope: SkillTree, prompt_skill: str = "") -> tuple[str, ...]:
    """The BMAD module skill ids a session of ``scope``'s CLI loads from a user root.

    Candidates are :func:`session_skill_candidates` plus every id a user root's
    ``bmod-*/bmod.toml`` lists under ``[bmod] skills``; one is kept only where
    :func:`skill_locate.locate` returns a user-root copy — so nothing with the
    switch off, and never a personal skill no BMAD module record names. Feeds the
    opencode allow-list and the run's user-root journal."""
    resolved = as_scope(scope)
    ids = list(session_skill_candidates(project, resolved, prompt_skill))
    for root in resolved.user_roots:
        if not root.unavailable and root.path is not None:
            ids += _module_skill_ids(root.path)
    kept: list[str] = []
    for skill in dict.fromkeys(ids):
        found = skill_locate.locate(project, resolved, skill)
        if found is not None and found.origin == "user":
            kept.append(skill)
    return tuple(kept)


def module_record_version(root: Path, skill: str) -> str | None:
    """``[bmod] version`` of the first ``bmod-*/bmod.toml`` in ``root`` whose
    ``[bmod] skills`` lists ``skill``, or None (no record names it, or it carries
    no version). Display only: the run journals it beside each user-root skill."""
    try:
        manifests = sorted(root.glob("bmod-*/bmod.toml"))
    except OSError:
        return None
    for manifest in manifests:
        data = _read_toml(manifest)
        bmod = data.get("bmod") if data is not None else None
        listed = bmod.get("skills") if isinstance(bmod, dict) else None
        if isinstance(listed, list) and skill in listed:
            return _bmod_version(manifest)
    return None


def skill_root_findings(project: Path, scopes: Iterable[SkillTree]) -> list[Finding]:
    """``skills.root`` ok lines: where each skill the run drives (the dev primitive
    and its review skills) resolved, per scope. Validate-only — never part of
    :func:`missing_base_skills`, whose caller in the run preflight prints every
    non-problem finding as a warning."""
    findings: list[Finding] = []
    for scope in _scope_items(scopes):
        found = _primitive_copy(project, scope)
        if found is None:
            continue
        located = [found]
        for skill in _review_skill_names(project, scope):
            copy = skill_locate.locate(project, scope, skill)
            if copy is not None:
                located.append(copy)
        for copy in located:
            where = "user root" if copy.origin == "user" else "project tree"
            findings.append(
                Finding(
                    SKILL_ROOT_CHECK,
                    "ok",
                    f"{copy.name} resolves from {copy.display} ({where})",
                    {
                        "tree": scope.tree,
                        "skill": copy.name,
                        "root": copy.root,
                        "origin": copy.origin,
                    },
                )
            )
    return findings


def _relay_executable() -> Path:
    """This installation's console entry point, independent of PATH: the invoked
    launcher when it is the ``bmad-loop`` script itself, else the sibling of the
    running interpreter. Raises ``ProfileError`` when it is not a readable,
    executable file."""
    name = "bmad-loop.exe" if os.name == "nt" else "bmad-loop"
    invoked = Path(sys.argv[0]).absolute()
    executable = invoked if invoked.name == name else Path(sys.executable).absolute().parent / name
    if not executable.is_file() or not os.access(executable, os.R_OK | os.X_OK):
        raise ProfileError(f"installed bmad-loop command is unavailable: {executable}")
    return executable


def _hook_command(project: Path, profile: CLIProfile, canonical_event: str) -> str:
    """Command for this installation's console entry point, independent of PATH."""
    del project, profile
    return f"{get_process_host().shell_quote(str(_relay_executable()))} relay {canonical_event}"


def _warn_unsafe_relay_path() -> None:
    """DW-346: print one advisory line when the relay executable ``init`` just
    registered carries shell metacharacters this host's hook quoting leaves
    exposed. Warn only — the registered command is unchanged and ``init`` still
    succeeds; ``validate`` repeats the check as ``hooks.relay-path-unsafe``."""
    try:
        executable = str(_relay_executable())
    except ProfileError:
        return  # registration would already have failed on this; nothing to add
    chars = get_process_host().unsafe_shell_chars(executable)
    if chars:
        print(
            f"  warning: installed relay path {executable} contains shell "
            f"metacharacter(s) {' '.join(chars)} this host's hook quoting leaves "
            f"unsafe — hook runs may fail; reinstall bmad-loop under a path without them"
        )


def relay_executable(command: str) -> Path | None:
    """Return the executable in an absolute POSIX or Windows relay command.

    A foreign path remains unusable on this host, but must still be recognized
    as managed so init and worktree provisioning replace its stale hook.
    """
    text = relay_executable_text(command)
    return Path(text) if text is not None else None


def relay_executable_text(command: str) -> str | None:
    """Return a relay command's executable exactly as registered.

    `Path` normalizes the spelling (on Windows it treats `\\` and `/` alike), so
    callers asking "would init write something different" compare this text.
    """
    parts = _installed_relay_parts(command)
    return parts[0] if parts is not None else None


# Canonical events an installed `bmad-loop relay <kind>` command may report — a
# command naming one of these is managed (deduped, stripped, replaced by init).
# Every canonical event, so the parked kinds (DW-348) a profile may map a native
# event straight to stay managed too; claude reaches them through `Notification`.
_RELAY_CANONICAL_EVENTS = frozenset(CANONICAL_EVENTS)


def _installed_relay_parts(command: str) -> tuple[str, str] | None:
    """`(executable text, canonical event)` of an installed console relay command."""
    for posix in (os.name != "nt", os.name == "nt"):
        try:
            parts = shlex.split(command, posix=posix)
        except ValueError:
            continue
        if len(parts) != 3 or parts[1] != "relay" or parts[2] not in _RELAY_CANONICAL_EVENTS:
            continue
        raw = parts[0].strip('"')
        for flavor in (PurePosixPath, PureWindowsPath):
            executable = flavor(raw)
            if executable.name in {"bmad-loop", "bmad-loop.exe"} and executable.is_absolute():
                return raw, parts[2]
    return None


def _legacy_relay_script(command: str) -> str | None:
    """Recognize only the Python command that old init actually registered."""
    parts = _legacy_relay_parts(command)
    return parts[0] if parts is not None else None


def _legacy_relay_parts(command: str) -> tuple[str, str, str] | None:
    """`(script, canonical event, interpreter token)` of an old copied-script relay.

    The interpreter is the command's FIRST token only (`python3`, `uv`, or an
    absolute path to either): `uv run --no-project python` resolves its `python`
    itself, so the word after it is not a PATH lookup this command makes.
    """
    for posix in (True, False):
        try:
            parts = shlex.split(command, posix=posix)
        except ValueError:
            continue
        if len(parts) < 3 or not parts[-1].isidentifier():
            continue
        script = parts[-2].strip('"')
        prefix = parts[:-2]
        # Non-POSIX shlex splits the historical Claude variable from its suffix.
        if script.startswith("/.bmad-loop/") and prefix[-1:] == ['"$CLAUDE_PROJECT_DIR"']:
            script = "$CLAUDE_PROJECT_DIR" + script
            prefix = prefix[:-1]
        if not prefix:
            continue
        normalized = script.replace("\\", "/")
        if PurePosixPath(normalized).parts[-2:] != (".bmad-loop", "bmad_loop_hook.py"):
            continue
        token = prefix[0].strip('"')
        interpreter = PurePosixPath(token.replace("\\", "/")).name.lower()
        if interpreter.startswith("python") and len(prefix) == 1:
            return script, parts[-1], token
        if interpreter in {"uv", "uv.exe"} and prefix[1:] == ["run", "--no-project", "python"]:
            return script, parts[-1], token
    return None


def _relay_canonical_event(command: str) -> str | None:
    """The canonical event a managed relay command reports, or None if unmanaged."""
    installed = _installed_relay_parts(command)
    if installed is not None:
        return installed[1]
    legacy = _legacy_relay_parts(command)
    return legacy[1] if legacy is not None else None


def _relay_command(command: object) -> bool:
    return isinstance(command, str) and (
        relay_executable(command) is not None or _legacy_relay_script(command) is not None
    )


def _commands_in_handler(handler: object) -> Iterator[str]:
    if not isinstance(handler, dict):
        return
    nested = handler.get("hooks")
    if isinstance(nested, list):
        for item in nested:
            if isinstance(item, dict) and isinstance(item.get("command"), str):
                yield item["command"]
    elif isinstance(handler.get("command"), str):
        yield handler["command"]


def _executed_commands_in_handler(handler: object) -> Iterator[str]:
    """Like `_commands_in_handler`, but only commands a CLI actually runs.

    A `type: prompt` (or any non-`command`) handler carrying a relay `command`
    never executes it, so it must not count as a registration. Nested
    (claude/codex/gemini) and flat (copilot/agy) shapes alike. Stripping keeps the
    any-shape `_commands_in_handler`: a managed command is removed wherever it sits.
    """
    if not isinstance(handler, dict):
        return
    nested = handler.get("hooks")
    if isinstance(nested, list):
        for item in nested:
            if (
                isinstance(item, dict)
                and item.get("type") == "command"
                and isinstance(item.get("command"), str)
            ):
                yield item["command"]
    elif handler.get("type") == "command" and isinstance(handler.get("command"), str):
        yield handler["command"]


def _hook_entry(dialect: str, command: str) -> dict:
    handler: dict = {"type": "command", "command": command}
    if dialect == "gemini-settings-json":
        handler["timeout"] = GEMINI_HOOK_TIMEOUT_MS  # Gemini timeouts are milliseconds
        return {"matcher": "", "hooks": [handler]}
    if dialect == "copilot-settings-json":
        handler["timeoutSec"] = COPILOT_HOOK_TIMEOUT_SEC  # Copilot timeouts are seconds
        return handler  # Copilot stores the handler directly in the event list
    if dialect == "antigravity-hooks-json":
        handler["timeout"] = ANTIGRAVITY_HOOK_TIMEOUT_SEC  # agy timeouts are seconds
        # agy's Stop event value is a flat list of handler objects — the handler
        # sits directly in the event list, with no matcher/hooks wrapper (unlike
        # gemini's grouped shape).
        return handler
    # claude-settings-json and codex-hooks-json share the schema
    return {"hooks": [handler]}


def hook_event_container(config: dict, dialect: str) -> dict:
    """The `native event -> handlers` map inside a parsed hook config.

    Most dialects nest it under "hooks". agy instead keys the file by hook GROUP
    name at the top level, so our relay lives under ANTIGRAVITY_HOOK_GROUP —
    reading "hooks" there yields {} and reports a correctly-installed relay as
    unregistered (issue #159). Every reader must go through this, or it drifts.
    """
    if dialect == "antigravity-hooks-json":
        container = config.get(ANTIGRAVITY_HOOK_GROUP, {})
    else:
        container = config.get("hooks", {})
    return container if isinstance(container, dict) else {}


VIBE_HOOKS_DIALECT = "vibe-hooks-toml"
# Vibe hook timeouts are seconds (HookConfig.timeout: float | None).
VIBE_HOOK_TIMEOUT_SEC = 30
_VIBE_HOOKS_HEADER_RE = re.compile(r"^\[\[hooks\]\]\s*(?:#.*)?$")


def load_hook_config(path: Path, dialect: str) -> dict:
    """Parse a hook config file into the normalized dict every merge/strip/
    registration helper works on.

    JSON dialects parse exactly as before. The ``vibe-hooks-toml`` dialect reads
    Vibe's TOML hooks file and normalizes its top-level ``[[hooks]]`` array of
    flat tables into the generic ``{"hooks": {event: [handler, ...]}}``
    container, so :func:`hook_event_container` and everything downstream need
    no per-dialect branch. Entries without a string ``name``/``command`` are
    dropped from the normalized view (the on-disk file is never rewritten by
    this reader).

    Raises ``json.JSONDecodeError`` / ``tomllib.TOMLDecodeError`` /
    ``UnicodeDecodeError`` / ``OSError`` for unreadable or unparseable files;
    callers that report a fault string catch those and name the dialect's format.
    """
    text = path.read_text(encoding="utf-8")
    if dialect != VIBE_HOOKS_DIALECT:
        return json.loads(text)
    data = tomllib.loads(text)
    if not isinstance(data, dict):
        return data
    hooks = data.get("hooks", [])
    container: dict[str, list] = {}
    if isinstance(hooks, list):
        for entry in hooks:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            command = entry.get("command")
            if not isinstance(name, str) or not isinstance(command, str):
                continue
            handler = {"type": entry.get("type", "command"), "command": command}
            if entry.get("timeout") is not None:
                handler["timeout"] = entry["timeout"]
            if entry.get("match"):
                handler["match"] = entry["match"]
            container.setdefault(name, []).append(handler)
    data["hooks"] = container
    return data


def _toml_basic_string(value: str) -> str:
    # JSON string escaping is a valid TOML basic string for the BMP content a
    # command line carries; json.dumps escapes control chars, quotes and
    # backslashes, which is all TOML basic strings require beyond literal text.
    return json.dumps(value, ensure_ascii=False)


def _vibe_relay_blocks(config: dict, dialect: str) -> list[tuple[str, str]]:
    """(native event, relay command) pairs the merged config carries, in order."""
    blocks: list[tuple[str, str]] = []
    for event, handlers in hook_event_container(config, dialect).items():
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            for command in _executed_commands_in_handler(handler):
                if _relay_command(command):
                    blocks.append((event, command))
    return blocks


def _vibe_hook_block(native_event: str, command: str) -> str:
    return (
        "[[hooks]]\n"
        f"name = {_toml_basic_string(native_event)}\n"
        'type = "command"\n'
        f"command = {_toml_basic_string(command)}\n"
        f"timeout = {VIBE_HOOK_TIMEOUT_SEC}\n"
    )


def hook_config_text(config: dict, dialect: str, original_text: str | None = None) -> str:
    """Serialize a merged hook config for writing.

    JSON dialects re-serialize the whole parsed document, as init always has.
    The ``vibe-hooks-toml`` dialect instead edits the ORIGINAL TEXT by block:
    every ``[[hooks]]`` table whose command is a managed relay (or a probe capture)
    is dropped, and one fresh ``[[hooks]]`` block per relay in the merged config is
    appended at EOF. Operator hooks, comments and every other byte of the file
    survive untouched — the core install has no comment-preserving TOML writer
    (tomlkit ships only with the [tui] extra), the same constraint policy.py's
    mux-backend writer documents. ``original_text=None`` builds a new file.
    """
    if dialect != VIBE_HOOKS_DIALECT:
        return json.dumps(config, indent=2) + "\n"
    desired = _vibe_relay_blocks(config, dialect)
    head_lines: list[str] = []
    kept_blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in (original_text or "").splitlines(keepends=True):
        if _VIBE_HOOKS_HEADER_RE.match(line.rstrip("\r\n")):
            current = [line]
            kept_blocks.append(current)
        elif current is None:
            head_lines.append(line)
        else:
            current.append(line)
    kept: list[str] = list(head_lines)
    for block in kept_blocks:
        block_text = "".join(block)
        try:
            parsed = tomllib.loads(block_text)
        except tomllib.TOMLDecodeError:
            kept.extend(block)  # not ours to judge; leave it alone
            continue
        entry = parsed.get("hooks", [{}])[0] if isinstance(parsed.get("hooks"), list) else {}
        command = entry.get("command") if isinstance(entry, dict) else None
        if isinstance(command, str) and (_relay_command(command) or PROBE_MARKER in command):
            continue  # managed relay/probe block: dropped, re-appended below
        kept.extend(block)
    text = "".join(kept)
    if text and not text.endswith("\n"):
        text += "\n"
    if desired:
        if text and not text.endswith("\n\n"):
            text += "\n"
        text += "".join(_vibe_hook_block(event, command) + "\n" for event, command in desired)
    return text


def _relay_in_handlers(handlers) -> bool:
    """True if any handler in a native-event list executes the relay command."""
    return isinstance(handlers, list) and any(
        _relay_command(command)
        for handler in handlers
        for command in _executed_commands_in_handler(handler)
    )


def _managed_hook_in_handlers(handlers) -> bool:
    """merge_hooks' dedup: a relay OR probe-capture command is already present."""
    return _relay_in_handlers(handlers) or PROBE_MARKER in json.dumps(handlers)


def strip_relay_hooks(config: dict, dialect: str) -> bool:
    """Drop every relay registration from a parsed hook config. True if any went.

    Worktree provisioning uses this on its first encounter with a config file.
    It removes both legacy copied-script commands and installed relay commands
    while preserving user handlers and temporary probe handlers.

    Only managed relay commands are removed, at command granularity: a matcher
    entry whose nested list holds a project command beside the relay keeps the
    entry and loses only the relay command. A probe-capture hook is a deliberate,
    temporary registration that no worktree seeding produces, and is left alone.
    Empty event lists are dropped; an empty container is left in place for
    `merge_hooks` to refill.
    """
    return _strip_commands(hook_event_container(config, dialect), _relay_command)


def _strip_commands(
    container: dict,
    predicate: Callable[[object], bool],
    native_events: Iterable[str] | None = None,
) -> bool:
    """Drop every command `predicate` selects from a `native event -> handlers` map.

    `native_events` limits the visit (default: every event in `container`). A
    non-list event value is not ours and is skipped. Removal is at command
    granularity for nested entries and whole-entry for flat ones; empty event lists
    are dropped. True if anything went. The predicate alone decides what is
    stripped, in both shapes.
    """
    removed = False
    for native_event in list(container if native_events is None else native_events):
        handlers = container.get(native_event)
        if not isinstance(handlers, list):
            continue
        kept = []
        for handler in handlers:
            if not any(predicate(c) for c in _commands_in_handler(handler)):
                kept.append(handler)
                continue
            # claude/codex/gemini wrap commands in a nested "hooks" list, and a
            # user may have added their own command beside the relay inside ONE
            # matcher entry — strip inside the list so theirs survives. copilot
            # and agy store the command dict flat in the event list, so a marker
            # match means the entry IS the relay and it drops whole.
            nested = handler.get("hooks") if isinstance(handler, dict) else None
            if isinstance(nested, list):
                surviving = [
                    c for c in nested if not (isinstance(c, dict) and predicate(c.get("command")))
                ]
                if surviving:
                    if len(surviving) != len(nested):
                        handler["hooks"] = surviving
                        removed = True
                    kept.append(handler)
                    continue
            removed = True
        if len(kept) != len(handlers):
            if kept:
                container[native_event] = kept
            else:
                del container[native_event]
    return removed


def _strip_hazardous_unmapped_relays(container: dict, registrations: Mapping[str, str]) -> bool:
    """Strip managed relays under natives outside `registrations` that would lie.

    A relay under an unregistered native event is hazardous when the canonical
    event it reports is `Stop` (it would complete sessions early) or one the
    registrations report from a different native event (the two disagree). For
    every profile that maps Stop (all that can complete) this is the same set
    `relay_registered` refuses. Any other relay there is left alone: it
    may belong to an alias profile sharing this config file (DW-409).

    `Stop` joins the set only through a registration reporting it, which every
    profile that can complete has. A Stop-less registration set (an alias mapping
    only `Notification`, or probe-capture commands, which parse to None) must not
    strip another alias's `Stop` relay from the native it legitimately sits under.
    `relay_registered` needs no such guard: it refuses a Stop-less map outright.
    """
    hazardous = {
        canonical
        for command in registrations.values()
        if (canonical := _relay_canonical_event(command)) is not None
    }

    def hazardous_relay(command: object) -> bool:
        return isinstance(command, str) and _relay_canonical_event(command) in hazardous

    unmapped = [native for native in container if native not in registrations]
    return _strip_commands(container, hazardous_relay, unmapped)


def relay_registered(config: dict, dialect: str, events: Mapping[str, str]) -> bool:
    """True if the relay is truthfully registered for a profile's `events`.

    `events` maps each native event to the canonical event it reports. Only
    executed (`type: command`) handlers count. Registered means every native event
    mapped to Stop — the completion signal — runs a relay reporting `Stop`, and no
    mapped native event runs a relay reporting a DIFFERENT canonical event: a
    SessionStart firing `relay Stop` would complete every session at launch, and a
    Stop firing `relay SessionEnd` never completes one. Other events need not be
    present.

    The same hazard reaches native events OUTSIDE `events` (DW-409): a claude
    `SubagentStop` firing `relay Stop` completes a session when a subagent ends. So
    a relay under an unmapped native that reports `Stop`, or a canonical event the
    map reports from a different native, is refused too. A relay there reporting a
    canonical event the map never names is accepted: profiles can share a config
    file, and it may be an alias profile's registration. For agy the same refusal
    covers every other top-level group, since agy runs them all (DW-490,
    `foreign_group_relay_hazards`).
    """
    container = hook_event_container(config, dialect)
    stop_natives = [native for native, canonical in events.items() if canonical == "Stop"]
    if not stop_natives:
        return False
    satisfied: set[str] = set()
    for native, canonical in events.items():
        handlers = container.get(native)
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            for command in _executed_commands_in_handler(handler):
                reported = _relay_canonical_event(command)
                if reported is None:
                    continue
                if reported != canonical:
                    return False
                satisfied.add(native)
    hazardous = {"Stop", *events.values()}
    for native, handlers in container.items():
        if native in events or not isinstance(handlers, list):
            continue
        for handler in handlers:
            for command in _executed_commands_in_handler(handler):
                if _relay_canonical_event(command) in hazardous:
                    return False
    if foreign_group_relay_hazards(config, dialect, events):
        return False
    return all(native in satisfied for native in stop_natives)


@dataclass(frozen=True)
class RelayRegistration:
    """One hooked profile's project hook config, as :func:`read_relay_registration`
    reads it.

    ``parsed`` is the loaded JSON (``{}`` when the file is missing or not JSON).
    ``registered`` is :func:`relay_registered` over it, False for a non-object top
    level and forced False by a malformed handler list. ``fault_detail`` is the
    config fault without the path ("is not valid JSON", "is not a JSON object",
    "has malformed handlers for A, B"), or None when the file is absent or parsed
    cleanly; a caller that must render a relative path joins it to
    ``profile.hooks.config_path`` itself."""

    config_path: Path
    parsed: object
    registered: bool
    fault_detail: str | None

    @property
    def fault(self) -> str | None:
        """``fault_detail`` behind the absolute ``config_path`` (validate's
        ``hooks.config-parse`` message), or None when there is no fault."""
        if self.fault_detail is None:
            return None
        return f"{self.config_path} {self.fault_detail}"


def read_relay_registration(project: Path, profile: CLIProfile) -> RelayRegistration:
    """The registration core shared by ``validate``'s ``hooks.*`` checks, the
    launch relay warning and ``probe-adapter``'s scan.

    It reads only ``project / profile.hooks.config_path``. Project-only is the
    contract (DW-645): a relay registered in a user- or local-scope settings file
    (or a CLI's managed/plugin hooks) is not seen here, though the CLI may still
    merge it; ``bmad-loop init`` registers the relay in the project config.

    A missing file is unregistered with no fault. Invalid JSON, a non-object top
    level, and a non-list handler value under a declared native event are faults
    (``fault_detail``) and read unregistered. Any other read error (``OSError``,
    ``UnicodeDecodeError``) propagates, as it always has for validate; a caller
    that must not raise catches ``(OSError, ValueError)``."""
    hook_config = project / profile.hooks.config_path
    if not hook_config.is_file():
        return RelayRegistration(hook_config, {}, False, None)
    fmt = "TOML" if profile.hooks.dialect == VIBE_HOOKS_DIALECT else "JSON"
    try:
        parsed: object = load_hook_config(hook_config, profile.hooks.dialect)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError):
        return RelayRegistration(hook_config, {}, False, f"is not valid {fmt}")
    if not isinstance(parsed, dict):
        return RelayRegistration(hook_config, parsed, False, f"is not a {fmt} object")
    registered = relay_registered(parsed, profile.hooks.dialect, profile.hooks.events)
    container = hook_event_container(parsed, profile.hooks.dialect)
    malformed = [
        event
        for event in profile.hooks.events
        if event in container and not isinstance(container[event], list)
    ]
    if malformed:
        return RelayRegistration(
            hook_config, parsed, False, f"has malformed handlers for {', '.join(malformed)}"
        )
    return RelayRegistration(hook_config, parsed, registered, None)


def missing_relay_events(config: dict, dialect: str, events: Mapping[str, str]) -> list[str]:
    """Native events in ``events`` with no executed relay reporting their canonical
    event, in map order.

    `relay_registered` answers only for the completion signal: a config written
    before a profile mapped a newer event (claude's ``StopFailure``) still passes
    it while that event never reaches the loop. This names what such a config
    lacks; ``bmad-loop init`` registers it in place. A relay that reports a
    different canonical event does not count — `relay_registered` refuses that
    config outright.
    """
    container = hook_event_container(config, dialect)
    missing: list[str] = []
    for native, canonical in events.items():
        handlers = container.get(native)
        present = isinstance(handlers, list) and any(
            _relay_canonical_event(command) == canonical
            for handler in handlers
            for command in _executed_commands_in_handler(handler)
        )
        if not present:
            missing.append(native)
    return missing


def foreign_group_relay_hazards(
    config: dict, dialect: str, events: Mapping[str, str]
) -> list[tuple[str, str]]:
    """`(group, native)` for each agy top-level group other than ours that lies.

    agy runs the hooks of EVERY top-level group, not only ANTIGRAVITY_HOOK_GROUP,
    so a relay hand-added to a user group fires as surely as ours (DW-490). A
    group's native event lies under the same rules `relay_registered` applies to
    the managed group: a mapped native whose executed relay reports a different
    canonical event, or an unmapped one whose relay reports `Stop` or a canonical
    event the map reports elsewhere. A truthful relay there is accepted but never
    satisfies registration. Other dialects have one container: always [].

    These groups are the operator's, so this only reports: `merge_hooks` never
    writes outside the managed group, and `init` warns instead of repairing.
    """
    if dialect != "antigravity-hooks-json":
        return []
    unmapped_hazardous = {"Stop", *events.values()}
    found: list[tuple[str, str]] = []
    for group, container in config.items():
        if group == ANTIGRAVITY_HOOK_GROUP or not isinstance(container, dict):
            continue
        for native, handlers in container.items():
            if not isinstance(handlers, list):
                continue
            expected = events.get(native)
            for command in (c for h in handlers for c in _executed_commands_in_handler(h)):
                reported = _relay_canonical_event(command)
                if reported is None:
                    continue
                lies = (
                    (reported != expected) if native in events else (reported in unmapped_hazardous)
                )
                if lies:
                    found.append((group, native))
                    break
    return found


def registered_relay_paths(
    config: dict, dialect: str, events: Iterable[str], project: Path
) -> list[tuple[Path, str]]:
    """Paths invoked by the actual managed commands in a hook config.

    Each path is paired with its registered spelling: the console relay's
    executable text as written in the command, or the legacy script path with
    the project directory substituted. The `Path` answers presence questions;
    the spelling answers whether init would now write something different.
    Only executed (`type: command`) handlers are read — nothing else runs.
    """
    container = hook_event_container(config, dialect)
    paths: list[tuple[Path, str]] = []
    for event in events:
        handlers = container.get(event)
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            for command in _executed_commands_in_handler(handler):
                executable = relay_executable_text(command)
                if executable is not None:
                    paths.append((Path(executable), executable))
                else:
                    script = _legacy_relay_script(command)
                    if script is not None:
                        path = Path(script.replace("$CLAUDE_PROJECT_DIR", str(project)))
                        paths.append((path, str(path)))
    return paths


def registered_relay_interpreters(config: dict, dialect: str, events: Iterable[str]) -> list[str]:
    """Interpreter tokens (`python3`, `uv`, ...) that legacy relay commands name.

    Only the command's first token, as registered, from executed handlers: an old
    copied-script relay whose interpreter cannot be found fails every hook run.
    """
    container = hook_event_container(config, dialect)
    interpreters: list[str] = []
    for event in events:
        handlers = container.get(event)
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            for command in _executed_commands_in_handler(handler):
                legacy = _legacy_relay_parts(command)
                if legacy is not None:
                    interpreters.append(legacy[2])
    return interpreters


def merge_hooks(config: dict, registrations: dict[str, str], dialect: str) -> tuple[dict, bool]:
    """Add relay registrations (native event -> command) to a hook config dict."""
    changed = False
    if dialect == "antigravity-hooks-json":
        # agy keys .agents/hooks.json by hook NAME at the top level (no "hooks"
        # wrapper); register every handler under one ANTIGRAVITY_HOOK_GROUP group.
        # Other named groups (user/plugin hooks) sit alongside and are preserved.
        group = config.setdefault(ANTIGRAVITY_HOOK_GROUP, {})
        if not isinstance(group, dict):
            raise ProfileError(
                f"{ANTIGRAVITY_HOOK_GROUP!r} in the hooks file is not a table; "
                "fix or remove it before registering the Stop hook"
            )
        for native_event, command in registrations.items():
            handlers = group.setdefault(native_event, [])
            if not isinstance(handlers, list):
                raise ProfileError(
                    f"hook event {native_event!r} under {ANTIGRAVITY_HOOK_GROUP!r} "
                    "is not a list; fix the hooks file before re-running init"
                )
            if any(
                _relay_command(existing) and command != existing
                for h in handlers
                for existing in _commands_in_handler(h)
            ):
                scoped = {ANTIGRAVITY_HOOK_GROUP: {native_event: handlers}}
                changed |= strip_relay_hooks(scoped, dialect)
                if native_event in scoped[ANTIGRAVITY_HOOK_GROUP]:
                    group[native_event] = scoped[ANTIGRAVITY_HOOK_GROUP][native_event]
                else:
                    del group[native_event]
                handlers = group.setdefault(native_event, [])
            if not _managed_hook_in_handlers(handlers):
                handlers.append(_hook_entry(dialect, command))
                changed = True
        changed |= _strip_hazardous_unmapped_relays(group, registrations)
        return config, changed
    if dialect == "copilot-settings-json":
        config.setdefault("version", 1)  # Copilot hook configs are versioned
    hooks = config.setdefault("hooks", {})
    for native_event, command in registrations.items():
        matchers = hooks.setdefault(native_event, [])
        if any(
            _relay_command(existing) and command != existing
            for h in matchers
            for existing in _commands_in_handler(h)
        ):
            # Scope the strip to this event. Profiles may share a config file;
            # their disjoint events must survive later registrations. (The
            # unmapped-event strip below is scoped the same way: it removes only
            # relays reporting Stop or a canonical event registered here from
            # another native. A Stop relay under an unmapped native completes
            # this profile's sessions early. Aliases whose maps put one canonical
            # event on different natives are contradictory for one CLI, so the
            # last merge wins: an accepted tradeoff — DW-409.)
            scoped = {"hooks": {native_event: matchers}}
            changed |= strip_relay_hooks(scoped, dialect)
            if native_event in scoped["hooks"]:
                hooks[native_event] = scoped["hooks"][native_event]
            else:
                del hooks[native_event]
            matchers = hooks.setdefault(native_event, [])
        # claude/codex/gemini nest handlers under "hooks"; copilot stores the
        # handler dict directly in the event list — the serialized scan covers
        # both shapes so a re-run stays idempotent for every dialect.
        if not _managed_hook_in_handlers(matchers):
            matchers.append(_hook_entry(dialect, command))
            changed = True
    changed |= _strip_hazardous_unmapped_relays(hooks, registrations)
    return config, changed


def _confined_to(target: Path, root: Path) -> bool:
    """True if ``target`` resolves *strictly below* ``root``.

    The profile/manifest guards (``names_tree_root``/``is_absolute_path``/
    ``has_parent_ref``) are lexical and run at load, so they cannot see a *link*:
    a `skill_tree` or `hooks.config_path` naming a perfectly project-relative
    directory that happens to be a symlink out of the tree passes all three. This
    is the resolve-time backstop the worktree side already had inline
    (``worktree_flow`` compares resolved-vs-raw before writing); the ``init`` path
    reached mkdir/rmtree/write with no such check. Refuses on OSError rather than
    degrading: a slot that cannot be inspected is not safe to write through.

    Strictly below, not merely inside, because ``is_relative_to`` is true for
    equal paths — the same "a path is relative to itself" hole this guard family
    exists to close in `provision_worktree`'s seed loop. `skill_tree = "skills"`
    where `project/skills` links back to `project` resolves to the root itself, and
    an equality-inclusive check would hand `_copy_skills` the project root: the
    bundled skill dirs land at top level, and `--force-skills` `rmtree`s any root
    directory whose name collides with one of them."""
    try:
        resolved, base = target.resolve(), root.resolve()
        return resolved != base and resolved.is_relative_to(base)
    except (OSError, RuntimeError):
        return False


TREE_OUTSIDE_CHECK = "skills.tree-outside"


def _resolved_text(path: Path) -> str:
    """``path`` resolved for a finding's ``target``; the raw spelling if resolving fails."""
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def skill_trees_outside(
    project: Path, repo_root: Path, trees: Iterable[SkillTree], *, isolation: str
) -> list[Finding]:
    """``skills.tree-outside``: a skill tree, or a skill the run needs from one,
    that a link carries out of where bmad-loop can follow it.

    Two shapes, judged by different roots because two different consumers refuse
    them:

    - The **tree itself** resolving outside ``project`` (a junction from
      ``.agents/skills`` to a global folder). ``init`` refuses to write through it
      (:func:`_confined_to`), so it is a ``warning`` — unless worktree isolation is
      on and it also leaves ``repo_root``, where seeding cannot copy a single skill
      out of it and the finding is a ``problem``. Its skill-level links are then
      not reported again.
    - A **required skill directory** — the resolved dev primitive plus the review
      skills it will invoke (:func:`required_review_skill_names`: the shape's
      ``required`` skills, or for a shape that cannot be read the
      merged-or-standalone fallback the worktree gate uses) — resolving outside
      ``repo_root``. An advisory (``when``-gated) reviewer is left out, as in
      :func:`base_skills_seed_incomplete`: it may never run, so its absence from a
      worktree cannot stall the session. Only worktree isolation reads skills through a copy,
      and its seeding skips a source outside the repo and then escalates the unit
      mid-run, so it is a ``problem`` there and no finding at all otherwise: in
      place, the session reads the link directly.

    A link that stays inside the repo (``.claude/skills -> .agents/skills``, the
    ``skills`` CLI's own layout) is fine on both counts. A skill that is absent or
    unresolved is :func:`missing_base_skills`' to report, not this check's.
    ``detail``: ``tree``, ``skill`` (skill-level only), ``target`` (the resolved
    path) and ``isolation``.

    For a :class:`SkillScope` the tree-level check covers its primary tree and the
    skill-level check the copies its scope locates in a project tree. A skill
    resolved from a user root is excluded: it is outside the repo by design, the
    session loads it natively, and worktree seeding never copies it."""
    worktree = isolation == "worktree"
    findings: list[Finding] = []
    for scope in _scope_items(trees):
        tree = scope.tree
        tree_dir = project / tree
        if not _confined_to(tree_dir, project):
            leaves_repo = not _confined_to(tree_dir, repo_root)
            target = _resolved_text(tree_dir)
            fatal = worktree and leaves_repo
            consequence = (
                "; worktree isolation cannot seed skills from outside the repo, so every "
                "isolated session would stall — install them per project or set "
                '[scm] isolation = "none"'
                if fatal
                else ""
            )
            findings.append(
                Finding(
                    TREE_OUTSIDE_CHECK,
                    "problem" if fatal else "warning",
                    f"{tree} resolves outside the project ({target}) — `bmad-loop init` "
                    f"refuses to install into it; install the skills into the project "
                    f"(`npx skills add` without -g) rather than linking the tree"
                    f"{consequence}",
                    {"tree": tree, "target": target, "isolation": isolation},
                )
            )
            if fatal:
                continue
        if not worktree:
            continue
        primitive = resolve_dev_primitive(project, scope)
        # only the reviewers the primitive will invoke, as the worktree's
        # required-skill gate; an unreadable review shape takes its same
        # merged-or-standalone fallback
        review_skills = required_review_skill_names(project, scope)
        required = (*((primitive,) if primitive is not None else ()), *review_skills)
        for skill in dict.fromkeys(required):
            found = skill_locate.locate(project, scope, skill)
            if found is not None and found.origin == "user":
                continue
            skill_dir = found.path if found is not None else tree_dir / skill
            if not skill_dir.is_dir() or _confined_to(skill_dir, repo_root):
                continue
            target = _resolved_text(skill_dir)
            rel = found.display if found is not None else f"{tree}/{skill}"
            findings.append(
                Finding(
                    TREE_OUTSIDE_CHECK,
                    "problem",
                    f"{rel} resolves outside the repo ({target}) — worktree "
                    f"isolation cannot seed a skill from outside the repo, so the isolated "
                    f"session would stall on it; install it into the project (`npx skills "
                    f'add` without -g) or set [scm] isolation = "none"',
                    {
                        "tree": tree,
                        "skill": skill,
                        "target": target,
                        "isolation": isolation,
                        **_root_detail(found),
                    },
                )
            )
    return findings


# Bound on one `<binary> --version` probe for the hook-event version gate.
CLI_VERSION_TIMEOUT_S = 10.0
# Successful probes by resolved binary path and profile env: one launch per
# binary per process, so worktree provisioning does not respawn the CLI for every
# story. The env is part of the key because a launcher's answer can depend on it
# (a version-manager shim, an `env node` launcher). A failed probe is not cached
# — the next registration tries again.
_cli_versions: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[int, int, int]] = {}


def cli_version(profile: CLIProfile) -> tuple[int, int, int] | None:
    """The installed CLI's version from ``<binary> --version``, or None when the
    binary is not on PATH, the run fails (spawn error, timeout, stop, nonzero exit)
    or prints no ``X.Y.Z``. Never raises: every None is an answer the caller turns
    into a visible "version unknown" note. The environment is the session's own
    (the profile's ``env`` over this process's), both to resolve the binary, as
    `codex_trust` does, and to run it: a launcher that finds its interpreter on
    the profile's PATH must find it here too."""
    session_env = {**os.environ, **profile.env}
    resolved = shutil.which(profile.binary, path=session_env.get("PATH"))
    if resolved is None:
        return None
    key = (resolved, tuple(sorted(profile.env.items())))
    cached = _cli_versions.get(key)
    if cached is not None:
        return cached
    try:
        run = childrun.run_argv(
            [resolved, "--version"],
            cwd=None,
            timeout=CLI_VERSION_TIMEOUT_S,
            env=session_env if profile.env else None,
        )
    except (OSError, subprocess.SubprocessError, ProcessHostError):
        return None
    if run.timed_out or run.interrupted or run.returncode != 0:
        return None
    version = parse_cli_version((run.stdout or "") + "\n" + (run.stderr or ""))
    if version is not None:
        _cli_versions[key] = version
    return version


def gated_hook_events(profile: CLIProfile) -> tuple[dict[str, str], list[str]]:
    """The profile's ``native -> canonical`` events this CLI install can carry, and
    one note per event left out (#865).

    A native event in ``hooks.event_min_versions`` is registered only when
    :func:`cli_version` reads a version at or above its floor: an older CLI may
    reject the whole hook config over one unknown key (Claude Code before 2.1.78
    skips the entire settings file, Stop relay included), so an unreadable
    version leaves the event out too. A profile with no floors never spawns the
    probe, and the validator refuses a floor on a Stop carrier, so the
    completion signal is never gated. Every caller surfaces the notes."""
    events = dict(profile.hooks.events)
    floors = profile.hooks.event_min_versions
    if not floors:
        return events, []
    version = cli_version(profile)
    notes: list[str] = []
    for native, floor in floors.items():
        need = parse_cli_version(floor)
        if native not in events or (version is not None and need is not None and version >= need):
            continue
        del events[native]
        found = "an unreadable version" if version is None else ".".join(map(str, version))
        notes.append(
            f"{native} hook not registered ({profile.name}): it needs {profile.binary} "
            f">= {floor}, found {found} — upgrade it and re-run "
            f"`bmad-loop init --cli {profile.name}`"
        )
    return events, notes


def strip_event_relays(config: dict, dialect: str, natives: Iterable[str]) -> bool:
    """Drop managed relay commands registered under ``natives``. True if any went.

    The other half of the version gate: a config written while the CLI was new
    enough keeps its gated relay after a downgrade, and that one entry can make
    the older CLI skip the whole file — so registration strips what it gated out.
    User handlers under the same native event stay."""
    return _strip_commands(hook_event_container(config, dialect), _relay_command, natives)


def _register_hooks(project: Path, profile: CLIProfile) -> int:
    if profile.hookless:
        print(f"  no hooks needed ({profile.name}): HTTP/SSE transport")
        return 0
    config_path = project / profile.hooks.config_path
    if not _confined_to(config_path, project):
        print(f"FAIL: hooks config_path escapes the project ({profile.name}): {config_path}")
        return 1
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config: dict = {}
    original_text: str | None = None
    if config_path.is_file():
        original_text = config_path.read_text(encoding="utf-8")
        try:
            config = load_hook_config(config_path, profile.hooks.dialect)
        except (json.JSONDecodeError, tomllib.TOMLDecodeError):
            fmt = "TOML" if profile.hooks.dialect == VIBE_HOOKS_DIALECT else "JSON"
            print(f"FAIL: {config_path} is not valid {fmt}; fix it and re-run init")
            return 1
    events, gate_notes = gated_hook_events(profile)
    try:
        registrations = {
            native: _hook_command(project, profile, canonical)
            for native, canonical in events.items()
        }
    except ProfileError as e:
        print(f"FAIL: {e}")
        return 1
    gated_out = [native for native in profile.hooks.events if native not in events]
    stripped = strip_event_relays(config, profile.hooks.dialect, gated_out)
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    changed |= stripped
    for note in gate_notes:
        print(f"  warning: {note}")
    if changed:
        # atomic_write_text, never write_text (#379), the same rule
        # `_worktree_local_exclude` states for its bytes sibling. This is a
        # read-modify-REWRITE of a file `init` does not own: the parse above kept
        # the operator's permission allowlist, env, MCP entries and their own
        # hooks, and every one of them is re-serialized here. `"w"` TRUNCATES
        # before writing, so a short write (ENOSPC, a full quota) publishes a
        # PREFIX of that JSON — and unlike the ledgers, this failure is loud in
        # the worst way: the next `init` reads it back, fails json.loads, and
        # prints "is not valid JSON; fix it and re-run init" (above) at a human
        # whose file this tool just shredded. The helper leaves the original
        # untouched on any raise. follow_symlinks stays at the default, matching
        # the `write_text` it replaces: `_confined_to` above resolves the path and
        # refuses anything landing outside the project, so the only links reaching
        # this write point back INSIDE it — an in-repo indirection the operator
        # arranged, which a name-replacement would orphan on the first init. That
        # rules out the confined writers too: they are no-follow by construction,
        # so this site takes the #597 flag and nothing else.
        # `require_writable_target=True` is that flag. `os.replace` needs write
        # permission on the parent DIRECTORY, never on the entry it replaces, so a
        # settings.json the operator had marked read-only was rewritten anyway and,
        # because the mode is inherited, came back reading `0444` with nothing in
        # the permission bits to record it. This file is the operator's own — the
        # parse above kept their allowlist, env and MCP entries — so a read-only one
        # is a `PermissionError`, which is what the `write_text` this replaced
        # raised (#597).
        atomic_write_text(
            config_path,
            hook_config_text(config, profile.hooks.dialect, original_text),
            require_writable_target=True,
        )
        print(f"  hooks registered ({profile.name}): {config_path}")
    else:
        print(f"  hooks already registered ({profile.name})")
    # DW-490: a lying relay in a group init does not own stays; say where it is.
    for group, native in foreign_group_relay_hazards(
        config, profile.hooks.dialect, profile.hooks.events
    ):
        print(
            f"  warning: {config_path} group {group!r} runs a bmad-loop relay under "
            f"{native!r} that reports the wrong event — init leaves groups it does not "
            f"own alone; remove that relay by hand"
        )
    return 0


def _walk_traversable_files(
    src,
    rel: str = "",
    _seen: frozenset[str] = frozenset(),
    _should_descend=None,
    _visit_dir=None,
    _suppress_errors: bool = True,
) -> Iterator[tuple[str, Traversable]]:
    """Yield the leaves of a Traversable tree as deterministic POSIX rels.

    ``iterdir`` recursion deliberately descends symlinked source directories, unlike
    the renderer's ``rglob`` enumeration in :func:`_absent_renderer_sources`. A
    branch-local real-path set terminates cycles without dropping a second sibling
    that points at the same shared tree.

    A directory the filesystem refuses to list is yielded as a leaf. That lets a
    copier decline content it cannot confirm while a result-side completeness check
    can still name the unreadable rel. Wheel Traversables have no real-path cycle leg.

    ``_should_descend`` and ``_visit_dir`` are private copier plumbing. The first may
    prune before ``iterdir`` (preserving no-clobber when a destination file stands
    where the source has a directory); the second sees every successfully enumerated
    directory, including empty ones. Keeping materialization after enumeration means
    an unreadable source directory never leaves an empty destination behind.
    """
    if _is_dir(src):
        try:
            real = str(src.resolve()) if isinstance(src, Path) else None
        except (OSError, RuntimeError, ValueError):
            if not _suppress_errors:
                raise
            yield rel, src
            return
        if real is not None and real in _seen:
            return
        if _should_descend is not None and not _should_descend(rel, src):
            return
        try:
            children = sorted(src.iterdir(), key=lambda entry: entry.name)
        except OSError:
            if not _suppress_errors:
                raise
            yield rel, src
            return
        if _visit_dir is not None and not _visit_dir(rel, src):
            return
        inner = _seen if real is None else _seen | {real}
        for child in children:
            child_rel = f"{rel}/{child.name}" if rel else child.name
            yield from _walk_traversable_files(
                child,
                child_rel,
                inner,
                _should_descend,
                _visit_dir,
                _suppress_errors,
            )
        return
    yield rel, src


def _is_file(path) -> bool:
    """Answer whether ``path`` is a usable file, total over filesystem faults.

    A refused probe and an absent/non-file path all mean the same thing to a reader
    or copier: there are no bytes it can promise to consume. Python <=3.13 raises on
    an entry below an unsearchable parent while 3.14 answers false; both fold to false
    here. The directory reading is deliberately different — see :func:`_is_dir`.
    """
    try:
        return path.is_file()
    except OSError:
        return False


def _is_dir(path) -> bool:
    """Answer whether a walk may have unseen content below ``path``.

    Refusal is true, not false: an unreadable source must reach the walk as a named
    leaf instead of collapsing into absence. Python 3.14 made ``Path.is_dir`` return
    false for faults older interpreters raise, so a false is re-asked with ``stat``.
    """
    try:
        if path.is_dir():
            return True
    except OSError:
        return True
    return _probe_refused(path)


# pathlib's version-dependent private ignored-error sets, copied here so absence and
# refusal retain the same meaning on every supported interpreter and platform.
_ABSENCE_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_ABSENCE_WINERRORS = (
    21,  # ERROR_NOT_READY: drive exists but is not accessible
    123,  # ERROR_INVALID_NAME
    1921,  # ERROR_CANT_RESOLVE_FILENAME: broken self-referential symlink
)


def _probe_refused(path) -> bool:
    """True when a false pathlib convenience probe actually means I/O refusal."""
    if not isinstance(path, Path):
        # A wheel Traversable has no stat() method and no permission mode to recover.
        return False
    try:
        path.stat()
    except OSError as exc:
        return (
            exc.errno not in _ABSENCE_ERRNOS
            and getattr(exc, "winerror", None) not in _ABSENCE_WINERRORS
        )
    except ValueError:
        # Embedded-null and otherwise invalid paths are absent, not refused.
        return False
    return False


def _occupied(path: Path) -> bool:
    """Whether a destination slot is taken, dangling symlinks included."""
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        # A slot that cannot even be inspected is not safe to write through.
        return True


def _copy_traversable(
    src,
    dst: Path,
    *,
    skip_existing: bool = False,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    copied_paths: list[Path] | None = None,
) -> bool:
    """Recursively copy a Traversable tree, optionally confined to a worktree.

    ``skip_existing`` remains the install helper's opt-in per-file no-clobber mode.
    Supplying ``worktree`` makes no-clobber mandatory, confines destinations,
    preserves the existing per-entry ``OSError`` handling for filesystem operations,
    and degrades resolve-time invalid paths at containment observers.
    ``repo_root`` additionally refuses real source entries resolving outside the main
    checkout. Wheel Traversables have no source containment leg.

    The shared walk classifies every source leaf through :func:`_is_file`; FIFOs,
    dangling links, and refused entries therefore have no copy/read path. Directory
    visits preserve main's existing empty-directory behavior and its boolean result:
    true means at least one directory or file actually landed, false means total no-op.

    ``copied_paths``, when supplied, receives every destination path that actually
    landed — each file written and each directory this call created — in walk order.
    The boolean answers the whole call, which under ``skip_existing`` is only ever
    "at least one descendant landed"; a caller that must know whether ONE named path
    landed cannot recover that from the boolean, and must not infer it from the
    entry's presence in a copied-something ledger either, because the no-clobber legs
    above skip occupied destinations one at a time and silently. Recording per path is
    what makes that question answerable: the returned boolean is exactly
    ``bool(appended entries)``, and membership is exact rather than parent-scoped
    (#592). Appends only — the caller owns the list and may share one across calls.
    """
    copied = False
    no_clobber = skip_existing or worktree is not None

    def source_contained(entry) -> bool:
        if repo_root is None or not isinstance(entry, Path):
            return True
        try:
            return entry.resolve().is_relative_to(repo_root)
        except (OSError, RuntimeError, ValueError):
            return False

    def target_for(rel: str) -> Path:
        return dst.joinpath(*rel.split("/"))

    def target_contained(target: Path) -> bool:
        if worktree is None:
            return True
        try:
            return target.resolve().is_relative_to(worktree)
        except (OSError, RuntimeError, ValueError):
            return False

    def should_descend(rel: str, entry) -> bool:
        target = target_for(rel)
        if not source_contained(entry) or not target_contained(target):
            return False
        if no_clobber and _occupied(target) and not _is_dir(target):
            # A file or dangling link sits where the source has a directory. It wins;
            # mkdir must never replace it or write through its target.
            return False
        return True

    def visit_dir(rel: str, entry) -> bool:
        nonlocal copied
        # Recheck after enumeration: iterdir may block while a source or destination
        # component is replaced, so the pre-walk containment result can go stale.
        if not should_descend(rel, entry):
            return False
        target = target_for(rel)
        existed = _occupied(target)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            if worktree is None:
                raise
            return False
        if not existed:
            copied = True
            if copied_paths is not None:
                copied_paths.append(target)
        return True

    for rel, child in _walk_traversable_files(
        src,
        _should_descend=should_descend,
        _visit_dir=visit_dir,
        _suppress_errors=worktree is not None,
    ):
        if not _is_file(child) or not source_contained(child):
            continue
        target = target_for(rel)
        if not target_contained(target) or (no_clobber and _occupied(target)):
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(child, Path):
                # Preserve modes for filesystem sources (notably vendor/bin/*).
                shutil.copy2(child, target)
            else:
                # Zip-imported Traversables expose no stat: content only.
                target.write_bytes(child.read_bytes())
        except OSError:
            if worktree is None:
                raise
            # `copy2` is `copyfile` FOLLOWED BY `copystat`, so a destination
            # filesystem that refuses the utime/chmod raises with the bytes already
            # fully written (measured). Reading that as "nothing happened"
            # under-reports twice: the entry is journaled as a no-op seed and loses
            # its `git add -A` shield, and the file's provenance goes missing — so an
            # unparseable config seeding really did supply would be blamed on the
            # branch (#592). Deleting the survivor instead would be worse: the
            # content is correct and only its metadata was refused, and dropping it
            # is the absent-config stall (#471). Count whatever survived — the
            # no-clobber leg above proved this slot was empty, so anything here now
            # is ours. A partial `write_bytes` on the zip leg counts too: the bytes
            # came from that source, and a re-arm re-seeds them whole.
            if not _occupied(target):
                continue
        copied = True
        if copied_paths is not None:
            copied_paths.append(target)
    return copied


# The shield's gate is the PROJECT support floor, `verify.GIT_FLOOR`, not a floor of
# its own. `extensions.worktreeConfig` and `git config --worktree` — the two things
# this shield is built out of — arrived in git 2.20 (git-worktree(1)), and that fact
# is still true; it simply stopped being the threshold. Keeping a second, lower
# number here is what used to force this module to write 2.20-era code, and it also
# read as the project's supported range from the outside (verify.py cited it as one).
# One floor, named once, in the module that owns the git chokepoint.

# The shield's mutual exclusion, held in the repository's COMMON dir so every
# worktree of a repo contends on one file — a per-worktree gitdir would give each
# concurrent run its own lock and exclude nothing. A dedicated file, never config
# or the exclude itself, per `file_lock`'s contract: the lock rides an open fd's
# inode, so anything written through `atomic_replace` swaps that inode out from
# under later acquirers. Zero bytes, and inside `.git` — never in the working tree,
# so it is not something the operator's `git add -A` can see.
_SHIELD_LOCK_NAME = "bmad-loop-shield.lock"

# THE ALTERNATIVE ARCHITECTURE, EVALUATED AND REJECTED — recorded here the way the
# `--includes` note below is, so a later reader does not re-propose it as a
# simplification of the whole block.
#
# Every finding in this family (an empty seed plus an activation that shadows what
# the seed failed to copy) exists because the shield SHADOWS a config key. One
# design dissolves the class outright: drop `core.excludesFile` entirely and instead
# unstage the tool paths in the orchestrator's own commit path — `git reset --
# <paths>` after the `add -A` at `verify.py:1891` and `:1932`. No shadow, so no
# seed, no `_shield_inherited_excludes`, no permanent `extensions.worktreeConfig`,
# no version floor. It is MECHANICALLY REACHABLE: those adds are the orchestrator's
# own, not an LLM's (no skill in `skills/` runs git).
#
# Rejected on the merits, for two reasons that are about correctness rather than
# scope:
#
# - It converts AMBIENT protection into CALL-SITE protection. An ignore binds
#   whoever runs the add; a reset covers only the call sites we remember to patch.
#   These adds run around disposable coding-CLI sessions that have shell access and
#   can stage and commit on their own initiative, so the shield has to hold for a
#   `git add -A` bmad-loop never issued. That actor is the one we cannot constrain,
#   and the reset design is the one that stops protecting against it.
# - It leaves the tool files permanently UNTRACKED-VISIBLE in the worktree. Every
#   `git status` a session runs would list the skill trees, the per-CLI hook config
#   and the seeded configs as untracked — inviting exactly the commit the shield
#   exists to prevent, from exactly that actor.
#
# The shadow is also structural, not an artifact of this implementation, so there is
# no third way to look for: gitignore(5) documents four pattern sources and the
# per-repo one is `$GIT_COMMON_DIR/info/exclude` — the COMMON dir, shared by every
# worktree. There is no per-worktree exclude file, `core.excludesFile` is singular,
# and git never concatenates the key across scopes. Checked against current sources
# at git 2.55.0, the newest release.


def _shield_shared_config(worktree: Path, shared: str, key: str, *opts: str) -> bytes | None:
    """`key`'s raw value in the SHARED config, or None when it is definitely ABSENT.

    Raises `GitError` when git did not answer. **rc 1 is the only non-zero rc that
    means "no such key"** (#384) — reading any other non-zero rc as an absence
    degrades the `core.bare` / `core.worktree` gates OPEN, and what they guard is
    irreversible: enabling `extensions.worktreeConfig` drops the exception that
    confined those keys to the main worktree, after which a genuine `core.worktree`
    starts applying to every linked worktree.

    The rc mapping, stable across the supported range, `GIT_FLOOR` to current git:

        absent key ......................... 1     malformed config file ..... 128
        missing file ....................... 1     --type=bool on a non-bool . 128
        `--file` naming a directory ........ 1     key present ................ 0
        unreadable file (EACCES, non-root) . 1     empty or valueless key ..... 0

    git-config(1) prefaces its own list with "Some exit codes are:", i.e. the list is
    not closed, and it documents a malformed file as ret=3 while git actually answers
    128 — so a `{0,1}`-closed reading is wrong on git's documentation AND on its
    behavior. Hence a funnel rather than a per-rc taxonomy.

    THE RESIDUAL THIS CANNOT CLOSE: a momentarily missing or unreadable `.git/config`
    answers **rc 1**, byte-identical to "no such key" — all four rc-1 rows above are
    the same answer from here. git exposes no way to separate them, so this is a
    bound on the interface rather than a defect. Deliberately NOT narrowed with a
    pre-`--get` stat: that is TOCTOU, which shrinks the window instead of closing it,
    adds a syscall to every probe, and trades a very rare silent-wrong for a less
    rare noisy-degrade. Bounded in practice because git rewrites config atomically
    (lock + rename), so only a non-git tool truncating in place can produce it.

    Returns the value RAW and undecoded — `core.worktree` is a path — so callers test
    presence with `is not None`, never truthiness. See the call sites for why.
    """
    answer = git_bytes(worktree, "config", "--file", shared, *opts, "--get", key)
    if answer.returncode == 0:
        return answer.stdout
    if answer.returncode == 1:
        return None
    detail = os.fsdecode(answer.stderr).strip() or f"git exited {answer.returncode}"
    raise GitError(f"git could not read {key} from the shared config: {detail}")


_SHARED_REPOSITORY_OCTAL = re.compile(r"[0-7]+")


def _shared_repository_is_private(value: str) -> bool:
    """Does `core.sharedRepository = value` leave the repository private to its owner?

    git's parse, mirrored (`setup.c::git_config_perm`): the keyword `umask` and the
    false booleans are private, `group`/`all`/`world`/`everybody` and the true
    booleans are not, and an octal value is a FILEMODE with the legacy 0/1/2
    special-cased ahead of it.

    For a filemode git masks the value with 0666, so private is `& 0066 == 0` — NOT
    "no execute bits" and NOT "equals 0600". `0711` IS private, because the mask
    discards the execute bits; `0755` is NOT, because its group/other READ bits
    survive it. Those two cases are why this is a mask test and not a literal set.

    `(mode & 0600) != 0600` is git's own `die()` condition, so such a value reaches
    us only in a repository git already refuses to operate on. It stays off the
    accept side with every other value git rejects.

    THE PATTERN IS DELIBERATELY STRICTER THAN `strtol`, in the refusing direction.
    git accepts leading whitespace and a leading `+` (`+0600` is private to git)
    which `[0-7]+` refuses — a false refusal, which this gate is contracted to
    prefer. Strictness in the other direction is the load-bearing half: Python's
    `int(value, 8)` accepts `0o600` and `0_600`, which git REJECTS, so parsing with
    Python's own rules would accept a repository git cannot open.

    THE EMPTY STRING IS EXCLUDED ON PURPOSE, and the `+` quantifier is what excludes
    it. `strtol("")` converts nothing, leaves `*end == 0` and yields 0, so git reads
    an explicitly empty value as PERM_UMASK, i.e. private. It is refused anyway,
    because `--get` answers an empty value and a VALUELESS `sharedRepository` line
    (PERM_GROUP, shared) with the same rc 0 and the same lone newline. What is
    refused there is the ambiguity, not the value — see the caller.
    """
    if value == "umask" or value.lower() in ("false", "no", "off"):
        return True
    if not _SHARED_REPOSITORY_OCTAL.fullmatch(value):
        return False
    mode = int(value, 8)
    if mode == 0:  # PERM_UMASK
        return True
    # The legacy 1 (PERM_GROUP) and 2 (PERM_EVERYBODY) need no special case here,
    # though git special-cases them ahead of its filemode branch: neither satisfies
    # `& 0600`, so both land on the refusal this line already returns. A
    # `mode in (1, 2)` arm would be indistinguishable from dead code (#384).
    return mode & 0o600 == 0o600 and mode & 0o066 == 0


def _shield_shared_repository(worktree: Path, common_dir: Path) -> str | None:
    """Refuse a repository configured to be SHARED BETWEEN OS USERS, else None.

    A repository shared between OS users is not a supported configuration
    (maintainer decision, #384): the shield creates files of its own inside `.git`,
    and making those work across OS users is out of scope. Refusing up front fails
    LOUDLY and identically for every user — journaled and notified — rather than
    behaving differently depending on who provisioned first.

    The gate runs ABOVE the shield's lock, so nothing is created in a shared
    repository at all. That is safe here and would not be for
    `extensions.worktreeConfig`: this key is static configuration the tool never
    writes, so there is no shared mutable state to serialize. It adds no version
    floor either — a plain `--get` with no `--type=`. `--type=` was itself a reason to
    keep the version gate above the probes when the gate was 2.20; at `GIT_FLOOR` it
    is far below the floor, and the gate leads for its unreadable-answer arm instead
    (see `_shield_enable_worktree_config`).

    AN ALLOWLIST, NOT AN ENUMERATION OF SHARED SHAPES: git accepts keywords,
    booleans, the legacy 0/1/2 and bare octal modes, so enumerating the shared ones
    leaves every value git adds later — and every value git rejects — silently
    opening the gate. Values git rejects really do reach here, since `rev-parse
    --absolute-git-dir` answers rc 0 for every one of them, `banana` included; the
    "it would have fatalled earlier" reasoning that fits other probes in this file
    does not hold. They fall off the allowlist deliberately: such a repository is
    already unusable (`git status` exits 128), so refusing costs nothing while
    guessing at a malformed value would.

    AN EMPTY VALUE AND A VALUELESS `sharedRepository` LINE ARE INDISTINGUISHABLE AND
    MEAN OPPOSITE THINGS: explicitly empty is PERM_UMASK (private), a valueless line
    is PERM_GROUP (shared), and `--get` answers both rc 0 with a lone b"\\n". Nothing
    separates them, so the empty answer REFUSES — a false refusal is a reported skip,
    a false accept is the bug this gate prevents.

    `removesuffix("\\n")`, NEVER `.strip()`: `--get` returns edge whitespace VERBATIM
    (a quoted `" umask"` comes back as b" umask\\n"), so stripping would widen a value
    git itself rejects straight into the accept set below. The case handling is
    asymmetric because git's is — keywords compared with strcmp, booleans with
    strcasecmp — so `FALSE` and `Off` are accepted while `UMASK` and `GROUP` are
    values git REJECTS.

    SCOPE, NARROWER THAN GIT'S OWN RESOLUTION: the read names the repository's
    SHARED CONFIG. git honors `core.sharedRepository` from a GLOBAL config too, so
    an operator's global setting is not consulted here and such a repository is
    still shielded — deliberately, since a global preference is not a statement that
    THIS repository is shared. What is refused is a repository CONFIGURED as shared,
    the shape `git init --shared` writes (`--shared=group` records the legacy
    `sharedrepository = 1`).

    WORKTREE SCOPE is unread too, and git DOES honor `core.sharedRepository` from a
    linked worktree's own `config.worktree`, which the `--file` read below answers
    rc 1 for. What makes that unreachable is the provisioning flow rather than
    anything here: the shield only ever runs on a worktree this process just created
    (`workspace.open_unit_workspace` -> `verify.worktree_add` ->
    `worktree_flow.provision_worktree`), `git worktree add` creates the admin dir
    with NO `config.worktree`, a re-mount prunes `.git/worktrees/<id>` whole, the
    MAIN worktree's `.git/config.worktree` does not reach a linked one, and the
    tree's only worktree-scoped write is the shield's own `core.excludesFile`. So
    the value has no writer and no window. If a re-provision path onto an EXISTING
    worktree is ever added, or anything upstream starts writing the unit worktree's
    config, this read must grow a second `--file <git_dir>/config.worktree` probe in
    the same change.
    """
    raw = _shield_shared_config(worktree, str(common_dir / "config"), "core.sharedRepository")
    if raw is None:
        return None
    value = os.fsdecode(raw).removesuffix("\n")
    if _shared_repository_is_private(value):
        return None
    # {value!r}: operator-authored text going into a journaled reason, and repr
    # neutralizes a newline in it — as the version gate above does.
    return (
        f"skipped the git-add shield ({worktree}): the repository's shared config sets "
        f"core.sharedRepository = {value!r}, and a repository shared between OS users is "
        "not a supported configuration — the provisioned tool files are not shielded "
        "from the unit's `git add -A`"
    )


def _shield_enable_worktree_config(worktree: Path, common_dir: Path) -> tuple[str | None, bool]:
    """May `git config --worktree` be made writable in this repo? `(reason, needs_enable)`.

    PROBE ONLY — it does not write. `needs_enable` is True when every gate passed
    and the caller must still set `extensions.worktreeConfig` itself; False when the
    repo already carries it (or when `reason` is set and nothing may be written).

    Answering is split from writing because enabling the extension is a PERMANENT
    repo-format change: performed here it precedes the seed, the write and the
    activation, so any degrade below it left the repo marked for a shield that never
    applied. The caller enables it immediately before the activation and rolls the
    flag back when the shield then fails to hold — including when the ENABLE ITSELF
    fails in a way that leaves the outcome unknown. The flag outlives a failed
    shield only where the rollback was DECLINED because a sibling worktree depends
    on it, or could not be made at all; the reason says which.

    `extensions.worktreeConfig` is what makes a per-worktree config file exist at
    all; without it `git config --worktree` either refuses outright (a repo with
    linked worktrees) or silently writes the SHARED config.

    Enabling it is refused in the two shapes git-worktree(1) (CONFIGURATION FILE)
    calls out: with `core.bare = true` or `core.worktree` in the shared config,
    enabling drops the exception that confines those keys to the main worktree, so
    they would start applying to every worktree. Git's remedy is a repo-layout edit
    the installer will not make behind an operator's back, so the shield degrades
    instead.

    It is refused a THIRD way, which is this project's rather than git's: an
    `extensions.worktreeConfig` already PRESENT but not `true` is an operator's
    explicit disable, and enabling over it would rewrite that declaration
    permanently — the same discipline as above, applied to the flag itself (#396).

    The version gate and the refusal probes STAY HERE, first. The gate is the
    PROJECT support floor (`verify.GIT_FLOOR`), not a capability threshold of this
    shield's own: `extensions.worktreeConfig` and `git config --worktree` arrived in
    git 2.20 and `--type=` in 2.18, all well below the floor, so on any supported git
    every probe below can answer. Refusing an unsupported git is therefore a POLICY
    decision, not a capability one — the enable is a permanent repo-format change,
    and git-worktree(1) says older git refuses a repository carrying the extension,
    so a git this project neither tests nor supports is exactly the one to withhold
    that write from. `_shield_shared_config`'s raise on any rc but 0 or 1 is defence
    in depth BEHIND this gate, not licence to relax it. The caller's `--type=path`
    excludesFile read rests on it too.

    The run, sweep and resume entrypoints already refuse an under-floor git outright
    (`cli._reject_under_floor_git`), so no supported path reaches this gate with one.
    It stays because its OTHER arm still fires on a perfectly current host: a git
    that cannot be spawned, times out, or answers unparseably reads as below the
    floor, and none of those may authorize the write.
    """
    # Polarity note: this gate reads an unreadable answer as REFUSE, while the funnel
    # below reads a bad rc as "git did not answer" and raises. Both fail closed, by
    # opposite-looking means, and unifying them would reverse one — an unanswerable
    # `git version` must refuse here, not degrade into a question about a key. Nor is
    # it a repo-config check: `git version` does no repository setup, so it exits 0
    # where `rev-parse` fatals 128 on a malformed `.git/config`. `git_below_floor`
    # folds all three unreadable shapes (bad rc, unparseable text, empty text) into
    # the one refusal this needs.
    if (found := git_below_floor(worktree)) is not None:
        return (
            f"skipped the git-add shield ({worktree}): bmad-loop supports git "
            f"{git_floor_text()} and newer, but git answered {found!r} — the shield "
            "enables extensions.worktreeConfig, a permanent repo-format change, and "
            "that is not made on an unsupported git"
        ), False
    # EVERY read below names the SHARED config as a file rather than going by scope
    # (`--local` resolves to it today; naming it keeps the checks honest if that
    # stops being true). Load-bearing for the first of them: `extensions.*` is
    # repo-format state git honors only from the repo's own config, so a
    # `worktreeConfig = true` in `~/.gitconfig` answering an unscoped read would be a
    # false "already enabled" — the write below skipped, the activation left to fatal
    # for want of the extension.
    #
    # And NO `--includes` on any of the three, which is the asymmetry a later reader
    # will want to "fix" — `--file` without it does miss a value an `include.path`
    # supplies. Adding it breaks both gates, because git's worktree SETUP reads
    # `core.bare` / `core.worktree` from the common config LITERALLY: it goes through
    # `git_config_from_file`, which does not respect includes (config.h).
    #
    # - The REFUSAL probes would start refusing repos git is perfectly happy to
    #   shield, leaving the provisioned tool files unshielded: include-supplied
    #   values of either key do nothing, while literal ones move a linked worktree's
    #   toplevel to the main checkout or fatal every command. (`core.bare` only
    #   because `is_bare_repository()` also requires no work tree, which every
    #   worktree here has — its inertness is a conjunction, not an absence.)
    # - The ENABLED probe is worse: an include-supplied `extensions.worktreeConfig`
    #   is not honored either (`git config --worktree` still fatals), because the
    #   `config.worktree` read is gated on the flag harvested by that same
    #   include-blind setup read — so `--includes` there is the same false "already
    #   enabled", and nothing is shielded.
    #
    # All of that is undocumented IMPLEMENTATION DETAIL, not a compatibility
    # contract: git has converted reads to respect includes before (2.39, protected
    # config). Flag availability was never the question: `--includes` dates to git
    # 1.7.10, far below the floor the gate above enforces.
    shared = str(common_dir / "config")
    carried = _shield_shared_config(worktree, shared, "extensions.worktreeConfig", "--type=bool")
    if carried is not None and os.fsdecode(carried).strip() == "true":
        return None, False  # already carried: nothing for the caller to write
    if carried is not None:
        # Present but NOT true: enabling over an operator's explicit disable is a stronger
        # intervention than enabling from ABSENT, and it is the SUCCESS path that does the
        # lasting damage — rewriting that declaration to `true` forever, unjournaled. The
        # shield degrades instead, which also puts #396's rollback deletion out of reach.
        #
        # `--type=bool` normalized the spelling away (`off`/`no`/`0`/`FALSE` all read back
        # `false`, measured at 2.34.1 and 2.55.0), so re-read it RAW for the reason and
        # neutralize it as the sharedRepository arm above does. A GitError from that read
        # propagates — the caller's tail degrades, and still nothing is enabled. `carried`
        # stands in only if the key stops existing between the two reads.
        raw = _shield_shared_config(worktree, shared, "extensions.worktreeConfig")
        value = os.fsdecode(carried if raw is None else raw).removesuffix("\n")
        return (
            f"skipped the git-add shield ({worktree}): the repository's shared config sets "
            f"extensions.worktreeConfig = {value!r}, explicitly disabling it, and the shield "
            "will not override an operator's declaration — the provisioned tool files are "
            "not shielded from the unit's `git add -A`"
        ), False
    bare = _shield_shared_config(worktree, shared, "core.bare", "--type=bool")
    if bare is not None and os.fsdecode(bare).strip() == "true":
        refused = "core.bare = true"
    elif _shield_shared_config(worktree, shared, "core.worktree") is not None:
        # `is not None`, NEVER truthiness: any value refuses, including an empty one.
        # `core.worktree = ""` and a valueless `worktree` line both answer rc 0 with a
        # lone b"\n", so truthiness holds today — but one `.strip()` makes it b"",
        # which is falsy, re-opening this gate for a key that IS set. The value is
        # never decoded or inspected: this key is a path and its mere PRESENCE refuses,
        # unlike `core.bare`, where only a true value disqualifies.
        refused = "core.worktree"
    else:
        # Cleared, not enabled. The write itself is the caller's, deferred to the
        # last moment before the activation (see the docstring).
        return None, True
    return (
        f"skipped the git-add shield ({worktree}): the repository's shared config sets "
        f"{refused}, which git requires moving into the main worktree's config.worktree "
        "before extensions.worktreeConfig may be enabled"
    ), False


def _shield_undo_extension(worktree: Path, git_dir: Path, common_dir: Path) -> str:
    """Undo the `extensions.worktreeConfig` THIS provisioning just enabled.

    Returns `""` when the repository is back in the state it was found in, or a
    clause naming the fault otherwise — never raises: every caller is already
    reporting a degrade, and this says what it could not undo.

    Callers MUST gate this on having enabled the flag themselves, or on not having
    been able to FIND OUT whether they did — which is what the enable's own raise
    means. Unsetting one the repository already carried would stop git reading the
    `config.worktree` files other worktrees may depend on, so the rollback is
    conditional, never unconditional cleanup.

    That caller-side gate is necessary and NOT sufficient (#384): `needs_enable`
    records what the PROBE saw, and the enable is an idempotent rc-0 no-op against a
    flag already `true`, so two concurrent provisionings that both probed an absent
    flag both believe they own it, and whichever one's activation fails would unset a
    flag the other's LIVE shield depends on — leaving its tool files stageable
    mid-run. The caller serializes the transaction under a repository lock, but a lock
    binds only its holders: an operator, an older bmad-loop, or `git sparse-checkout`
    can set the same flag outside it.

    EXCLUDING OUR OWN `git_dir` IS LOAD-BEARING: a `config.worktree` there is the
    half-written product of the very activation whose failure prompted this rollback
    (a timeout can leave one behind), so counting it as a dependent would suppress
    the rollback.

    WHAT IT DOES NOT COVER: a non-lock-taking party between its own enable and its
    own activation owns the flag while having written nothing yet, so the scan cannot
    see it and this rollback unsets it. Bounded — its `git config --worktree` then
    fatals for want of the extension (rc 128 — a sibling exists by construction here;
    in a single-worktree repo `--worktree` instead exits 0 and writes the SHARED
    config), so its shield degrades with a REPORTED reason rather than going silently
    inert. The opposite error is accepted too: a stale admin dir git has not pruned yet
    counts as a dependent, costing a flag left enabled and nothing else.
    """
    try:
        # The main worktree's own, then every SIBLING's — never ours (above).
        others = [common_dir / "config.worktree"]
        others += [
            d / "config.worktree"
            for d in (common_dir / "worktrees").iterdir()
            if d.resolve() != git_dir
        ]
        dependent = next((str(p) for p in others if p.exists()), None)
    except (OSError, RuntimeError, UnicodeError) as e:
        # Conservative on purpose, and the asymmetry is the argument: skipping
        # leaves a reported flag this call did not earn, while unsetting one that IS
        # depended on silently un-shields a live worktree. So an unreadable scan
        # counts as a dependent.
        #
        # The tuple mirrors the caller's tail minus `GitError` (nothing here spawns
        # git), and the members beyond `OSError` are what keeps the "never raises"
        # promise true: on the 3.11/3.12 floor `Path.resolve()` raises `RuntimeError`
        # for a symlink loop rather than `OSError`, and `UnicodeError` covers the
        # `fsdecode` of a worktree admin-dir name on Windows.
        dependent = f"the scan for sibling worktrees failed ({e})"
    if dependent is not None:
        return (
            "; extensions.worktreeConfig was deliberately LEFT enabled — "
            f"{dependent} exists, so another worktree's shield depends "
            "on the flag and unsetting it would stop git reading that file"
        )
    try:
        # `--unset-all`, and rc 5 counts as SUCCESS: an uncertain ENABLE routed here
        # makes an absent flag reachable, and `--unset` of an absent key exits 5 —
        # reporting that as a failed rollback would be false.
        #
        # `--unset` alone could not simply treat 5 as success, because git-config(1)
        # gives that code TWO meanings — the key did not exist, or MULTIPLE LINES
        # matched — so a doubled key that SURVIVED would report a clean rollback.
        # Stable across the supported range to current git: `--unset` against a doubled key
        # exits 5 and removes NOTHING, while `--unset-all` exits 0 and removes both
        # lines, collapsing rc 5 to the single meaning "no line matched".
        undone = git_bytes(worktree, "config", "--unset-all", "extensions.worktreeConfig")
        if undone.returncode in (0, 5):
            return ""
        detail = os.fsdecode(undone.stderr).strip() or f"git exited {undone.returncode}"
    except (GitError, UnicodeError) as e:
        # the rollback's OWN git can time out or fail to spawn: a read-only `.git` or
        # a dead git fails this unset for the same reason it failed the activation.
        #
        # `UnicodeError` is the `fsdecode` of git's stderr one line up (#394): Windows
        # decodes utf-8/surrogatepass, which REJECTS a lone invalid byte, so without it
        # a codec fault escapes a function contracted never to raise (POSIX decodes
        # with surrogateescape and never raises). `OSError`/`RuntimeError` are
        # deliberately absent, so this is NOT a copy of the sibling scan's tuple above:
        # nothing in this block resolves a path, which is what those two are there for.
        detail = str(e)
    # Both clauses HEDGE whether this shield set the flag, and must: reached from the
    # enable's own raise, a spawn failure can kill the enable and this unset alike,
    # having written nothing at all. No precision is lost — `needs_enable` is
    # probe-derived and cannot tell "we enabled it" from "we both thought we did".
    return (
        "; extensions.worktreeConfig could NOT be "
        f"rolled back ({detail}) — if this shield set the flag, the repository keeps "
        "a permanent format change that shields nothing"
    )


# The Git for Windows FORK patches `xdg_config_home_for` (`path.c`) to prefer
# `%APPDATA%/Git/<file>` over the `$HOME/.config/git/<file>` upstream computes,
# from this version onward (absent at 2.45, absent upstream at every version).
# `_shield_home_git_ignore` gates on it (#403).
_APPDATA_IGNORE_GIT = (2, 46)


def _shield_file_exists(candidate: Path) -> bool:
    """git's OWN existence predicate, which is `lstat(f, &sb) == 0` (`dir.c`).

    Deliberately NOT `Path.is_file()`. `lstat` succeeds on a DIRECTORY and on a BROKEN
    SYMLINK, so `xdg_config_home_for` selects those exactly as it selects a regular
    file, and a narrower test here would reject what the fork accepts — sending this
    module down the `$HOME` arm git is NOT reading, which is #403's over-ignore
    direction rather than a safe fall-through.

    Selecting is not the same as being able to MIRROR, and the two non-regular shapes
    part company right there — the caller distinguishes them:

    - a BROKEN SYMLINK is dropped by git's own `access_or_warn(..., R_OK)` gate, whose
      `ENOENT` counts as an ignorable missing file, so git loads no patterns and runs
      on. The caller's `is_file()` seeds nothing, which mirrors that exactly.
    - a DIRECTORY passes that same `access(R_OK)` gate, so git goes on to
      `add_patterns_from_file_1` and `die("cannot use %s as an exclude file")`. Git
      does not run at all, and an empty seed would model a FATAL as a permissive
      success — see `_shield_home_git_ignore`, which refuses that shape.

    Swallows `OSError` alone — a candidate this process cannot stat is one the shield
    must treat as absent, exactly as `file_exists` reports a failed `lstat`.
    """
    try:
        os.lstat(candidate)
    except OSError:
        return False
    return True


def _shield_home_git_ignore(worktree: Path) -> Path:
    """`$HOME/.config/git/ignore` — git's XDG fallback — asked of GIT, not of Python.

    `Path.home()` is the obvious spelling and it is WRONG on Windows, the one
    platform where git's home and Python's are derived differently. Git locates this
    fallback with `getenv("HOME")` everywhere (`path.c::xdg_config_home`), but on
    Windows `compat/mingw.c::setup_windows_environment()` DERIVES `HOME` inside the
    git process first, preferring `HOMEDRIVE`+`HOMEPATH` (only when that names a real
    directory) over `USERPROFILE`; Python's `ntpath.expanduser` has the OPPOSITE
    precedence and never consults `HOME` at all. Git Bash and MSYS2 set `HOME`; a
    domain-joined machine's `HOMEDRIVE`+`HOMEPATH` may be a network home share.
    Either makes the two disagree.

    The miss is SILENT, and it is #384's own harm through the platform split: the
    wrong path is simply not a file, the seed comes back empty, and the caller's
    activation then SHADOWS the global ignore file git really reads.

    So ask git. `--type=path` interpolates a leading `~/` through the same
    `getenv("HOME")` git uses for the fallback itself, so the answer is correct by
    construction on every platform and names no environment variable. `-c` is COMMAND
    scope, the most specific git has, so the probe's value cannot be outranked by the
    operator's config. The answer comes back NUL-terminated at rc 0; with `HOME`
    unset git exits 128 and applies no fallback at all.

    That `$HOME` answer is the whole of the fallback UPSTREAM, and is not on **Git
    for Windows >= 2.46** (#403). The fork patches `xdg_config_home_for`
    (`git-for-windows/git`, `path.c`) to prefer `%APPDATA%/Git/<file>` whenever that
    file EXISTS, warning that it ignored the `$HOME` one when both are there. Counted
    per tag: present at 2.46.0.windows.1 and 2.55.0.windows.3, absent at
    2.45.0.windows.1 and 2.20.0.windows.1, absent from upstream `git/git` entirely.
    PROVENANCE: source-read through #403, **NOT measured on a Windows machine** — no
    runtime observation of Git for Windows was available, and Windows CI cannot supply
    one either (the runners carry no `%APPDATA%\\Git\\ignore`, so they can show only
    that nothing broke).

    The APPDATA arm below closes a harm that ran in BOTH directions, each silent.
    APPDATA file only: this returned a `$HOME` path that is typically not a file, the
    seed came back empty with `reason is None`, and the caller then activated a
    worktree-scoped `core.excludesFile` SHADOWING the file git really reads — so
    everything the operator globally ignores became visible to `git add -A` and swept
    into the story commit. BOTH files present: git uses the APPDATA one and says so,
    while this seeded the `$HOME` one — copying patterns git is not applying, so the
    worktree OVER-ignored and session-created files went silently missing instead.

    Raises `GitError` on any non-zero rc, INCLUDING the `HOME`-unset one. Proceeding
    would be a guess, and a guess here is silent: the caller seeds nothing and
    activates over whatever git does read. git's message is deliberately NOT matched
    to tell "no HOME" apart from a transient fault, because that wording is
    version-dependent. A `HOME`-less environment therefore skips the shield with a
    reported reason; only a definite absent may be silent in this caller.
    """
    # Cheap-first, and every arm that does not MATCH falls through to the `$HOME`
    # probe below — no APPDATA, no such file, an unanswerable `git version`, upstream
    # git, a fork below 2.46. That fall-through is the conservative direction: it is
    # exactly the pre-fix behavior, and a git too dead to report its version is not
    # absolved by it, because the probe below raises its own `GitError` on the same
    # git and the caller degrades with a reason.
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidate = Path(appdata) / "Git" / "ignore"
        # LOAD-BEARING, and it mirrors the fork's own `file_exists` precondition
        # EXACTLY rather than approximately — see `_shield_file_exists` for why an
        # `is_file()` here would reject a directory and a broken symlink that git
        # itself selects. It is also what keeps the cost at one `lstat` on every other
        # platform: only a candidate that exists is worth the extra spawn below.
        if _shield_file_exists(candidate):
            # Gated on the FORK STRING, deliberately NOT `sys.platform` (#403). The
            # preference is a patch carried by one FORK, not a property of the OS:
            # Cygwin, MSYS2 and WSL gits run on Windows hardware without it, and a
            # `win32` test would hand them the wrong file. This module has no
            # `sys.platform` branch anywhere else, and asking git what it is keeps the
            # tests honest — they fake a version string, never a platform.
            version = git_bytes(worktree, "version")
            if version.returncode == 0:
                reported = os.fsdecode(version.stdout)
                if ".windows." in reported and git_version_at_least(reported, _APPDATA_IGNORE_GIT):
                    if candidate.is_dir():
                        # SELECTED by git and then UNUSABLE by it: `access(R_OK)`
                        # succeeds on a readable directory, so git reaches
                        # `add_patterns_from_file_1` and dies ("cannot use %s as an
                        # exclude file"). Returning it would seed nothing — and an
                        # empty seed here is not the faithful mirror it is for a broken
                        # symlink, it is a FATAL rendered as a permissive success:
                        # activating a worktree-scoped `core.excludesFile` SHADOWS the
                        # broken path, so the unit's `git add -A` would run happily
                        # where the operator's own git refuses to run at all, and the
                        # misconfiguration would never surface.
                        #
                        # `is_dir()` FOLLOWS the link deliberately: a symlink to a
                        # directory is the same fatal. A broken one is not a directory
                        # and falls through to be seeded as empty, which is what git
                        # does with it.
                        raise GitError(
                            f"git's global ignore path is a directory ({candidate}) — "
                            "git for Windows selects it and then cannot read it"
                        )
                    return candidate
    key = "bmadloop.xdghomeprobe"
    probe = git_bytes(
        worktree, "-c", f"{key}=~/.config/git/ignore", "config", "-z", "--type=path", "--get", key
    )
    if probe.returncode != 0:
        detail = os.fsdecode(probe.stderr).strip() or f"git exited {probe.returncode}"
        raise GitError(f"git could not resolve its own home directory: {detail}")
    return Path(os.fsdecode(probe.stdout.split(b"\0", 1)[0]))


def _shield_inherited_excludes(worktree: Path) -> bytes:
    """The BYTES of whatever `core.excludesFile` this worktree resolves to now.

    A worktree-scoped `core.excludesFile` SHADOWS the operator's own: git reads the
    key from the most specific scope that sets it, never concatenating scopes. Not
    carrying their patterns over would un-ignore, inside the worktree, everything
    they ignore globally — and `git add -A` would commit it. The caller seeds once,
    at creation, so the copy never fights later edits to the private file.

    BYTES, never decoded text: exclude entries are path patterns, POSIX paths are
    arbitrary bytes, and one non-UTF-8 byte collapsed a `read_text` seed to empty —
    after which the activation SHADOWED what it failed to copy. Copying verbatim
    also keeps every pattern intact for the caller's dedupe; git reads the result
    either way, stripping a trailing `\\r` from an exclude line and skipping a
    UTF-8 BOM.

    FOUR outcomes (#384). The first two are silent; the other two RAISE, and the
    caller's tail turns that into the degrade reason that skips the activation.

    - ABSENT is silent, empty, and the ONLY outcome that falls back: `--get` of an
      unset key exits 1, and `is_file()` false says the fallback file is not there.
      Reaching that fallback can itself fail — `_shield_home_git_ignore` raises, and
      an unresolvable home is UNKNOWN, not absent.
    - DISABLED is silent and empty too, and is NOT absent. An explicitly EMPTY
      `core.excludesFile` means "no excludes file at all", and git honors that
      literally: `-z --get` answers rc 0 with a lone NUL, git loads no patterns, and
      does NOT reach for XDG (`dir.c` guards that fallback on a NULL `excludes_file`;
      an empty value is not NULL — unchanged across the supported range to master).
      Reading it as unset instead seeds and activates the XDG file's patterns —
      OVER-ignoring, so files the operator deliberately stopped ignoring go silently
      missing from `git add -A`.
    - PRESENT BUT UNREADABLE propagates: a read `OSError` (EACCES, EIO) reaches the
      caller's degrade arm — activating over patterns that could not be copied
      shadows them exactly as an empty seed did.
    - UNKNOWN propagates too, in TWO shapes: a raised `GitError`, and any returncode
      that is neither 0 nor 1. A fault means we did not FIND OUT; swallowing it maps
      UNKNOWN onto ABSENT and activates a key shadowing the file it failed to read.
    """
    # -z, not a bare read plus `.strip()`. `--type=path --get` returns leading and
    # trailing whitespace VERBATIM, because git writes such a value quoted and it
    # round-trips. So an operator whose excludesFile ended in a space had the strip
    # mangle the path, `is_file()` read absent, the seed come back empty, and the
    # activation shadow the file it never copied. `-z` terminates the value with NUL
    # instead.
    #
    # The answers below hold at `GIT_FLOOR` (the version refusal in
    # `_shield_enable_worktree_config` has already run, so the floor is the oldest git
    # that reaches this line) and at 2.55: `-z` expands `~`, gives an unset key rc 1 +
    # empty stdout, an empty value a lone NUL at rc 0, a multi-valued key the LAST
    # value + NUL at rc 0, and a relative value verbatim.
    answer = git_bytes(worktree, "config", "-z", "--type=path", "--get", "core.excludesFile")
    raw = answer.stdout.split(b"\0", 1)[0]
    if answer.returncode == 0:
        if not raw:
            # DISABLED: an explicit "no excludes file", so there is nothing to copy
            # and NO fallback to reach for — see the docstring. The arm is inert on
            # its own (`Path(os.fsdecode(b""))` is `.`, which reads `is_file()` false),
            # so what separates DISABLED from ABSENT is the rc-FIRST condition above,
            # and restoring `and raw` on it is the only faithful ablation.
            return b""
        source = Path(os.fsdecode(raw))
        if not source.is_absolute():
            # `--type=path` expands `~` and stops there: a RELATIVE value comes back
            # verbatim. Git resolves such a value against the worktree's TOP LEVEL —
            # observed rather than specified (it falls out of git's setup chdir), and
            # it holds here because every git call goes through `_run_git`'s
            # `git -C <worktree>`. Python would resolve it against this process's cwd,
            # wherever the orchestrator was launched — the wrong file or, far more
            # often, none, and `is_file()` false is SILENT: the operator's patterns
            # would not be carried and the activation below would shadow them anyway.
            source = worktree / source
    elif answer.returncode != 1:
        # UNKNOWN, through git's OTHER failure shape. rc 1 is the ONLY non-zero rc
        # that means "no such key"; every other one is git saying it could not answer,
        # and routing those to the fallback below is the same UNKNOWN-as-ABSENT
        # mistake the raised shape is caught for.
        #
        # No STATIC config value reaches this branch: a `core.excludesFile` of
        # `~nosuchuser/ignore` does make THIS read exit 128, but git expands that same
        # value while parsing core config for any command that sets the repository up,
        # so `rev-parse --absolute-git-dir` in the caller fatals identically and the
        # shield SILENTLY SKIPS above this line. What occupies this branch is a fault
        # arriving BETWEEN that rev-parse and this read, and the caller sets that
        # window's width: the rev-parse runs before the repo-scoped lock, this read
        # after it, and POSIX `flock` blocks INDEFINITELY, so a run waiting on a
        # sibling worktree's shield sits in it for the sibling's whole git
        # transaction. Such a fault can CLEAR while an activation performed over it
        # lasts as long as the worktree.
        #
        # A FUNNEL rather than a per-rc taxonomy: git-config(1) allocates several
        # failure codes, and anything that is not "answered" or "no such key" is not
        # an answer.
        detail = os.fsdecode(answer.stderr).strip() or f"git exited {answer.returncode}"
        raise GitError(f"git could not resolve core.excludesFile: {detail}")
    else:
        # ABSENT (rc 1, an unset key): git's documented fallback (gitignore(5)), and
        # the ONLY outcome that gets one.
        #
        # `XDG_CONFIG_HOME` this process may read for itself: git reads the same
        # variable from the same environment (`_run_git` passes `os.environ`
        # through), and set-but-empty counts as unset for BOTH — git's guard is
        # `if (config_home && *config_home)`, the falsy check below is the same
        # test. The `$HOME` limb is the one Python cannot answer; see
        # `_shield_home_git_ignore` for why it is asked of git instead.
        xdg = os.environ.get("XDG_CONFIG_HOME")
        source = Path(xdg) / "git" / "ignore" if xdg else _shield_home_git_ignore(worktree)
        if not source.is_absolute():
            # THE SAME DEFECT AS THE RELATIVE `core.excludesFile` ABOVE: this branch
            # reproduces git's fallback, so it must reproduce git's RESOLUTION too. A
            # relative XDG_CONFIG_HOME is invalid per the XDG base-directory spec, but
            # git does not ignore it: it HONORS the value and resolves it against the
            # worktree's TOP LEVEL, while Python would resolve it against the
            # orchestrator's launch cwd. The miss is SILENT — `is_file()` false, an
            # empty seed, and then the activation shadows the file git really reads.
            source = worktree / source
    # `is_file()` is the ABSENT test and swallows its own OSError; `read_bytes`
    # on a file that exists but cannot be read raises, deliberately (docstring).
    return source.read_bytes() if source.is_file() else b""


def _shield_verify_activation(worktree: Path, exclude: Path) -> str | None:
    """Why the just-written `core.excludesFile` is NOT the one git reads, or None.

    A successful `git config --worktree core.excludesFile` proves the value was
    WRITTEN, not that it is in FORCE. git resolves the key from the most specific
    scope that carries it, and `command` — a scope fed by the ENVIRONMENT the
    orchestrator was launched with — outranks `worktree`. So an operator carrying an
    ambient `core.excludesFile` gets a shield that reports success and whose private
    file is never read: the provisioned tool files stay stageable by the unit's
    `git add -A`, with no degrade reason to journal. The check has git NAME the winning
    scope rather than leaving it inferred from the value that came back.

    So the post-condition is asked of git. Detecting the ORIGIN instead —
    `GIT_CONFIG_COUNT` and friends in `os.environ` — is the enumeration this function
    exists to avoid, and `--show-scope` strengthens that argument rather than retiring
    it: nothing here reads `os.environ`, and git folds the whole channel family into
    the single token `command` on the same single call, so every channel — and whatever
    git adds next — arrives already LABELED, and the degrade reason names the family
    without this code enumerating it. The evidence for why enumerating was never viable
    stands: `GIT_CONFIG_PARAMETERS` is carried in two mutually incompatible encodings
    across the supported range, `GIT_CONFIG_COUNT` is one more channel to remember (it
    sits below `GIT_FLOOR`, so it is always present and always another thing to read),
    and a `git -c` on a session's own command line never appears in our environment at
    all. Asking git what it RESOLVED costs one call and covers all of them.

    `--show-scope` is git 2.26, which was above the old 2.20 gate this shield used to
    carry; at `GIT_FLOOR` it is present on every supported git, which is what unblocked
    it (#692). Under `-z` the answer is `scope NUL value NUL` — measured at BOTH ends of
    the supported range, git 2.34.1 (the floor itself) and git 2.55.0, where the flag
    also leaves the rc taxonomy alone: an absent key is still rc 1 with or without it.
    The scope tokens git documents are `system`, `global`, `local`, `worktree` and
    `command`. The scope refines the MESSAGE and nothing else: a byte-identical value
    returns None whatever scope supplied it, since the post-condition is that git reads
    the file we wrote and provenance is not a fault; every mismatch degrades; the scope
    only decides what the reason tells the operator to go looking for.

    The read shape is the seed read's: `-z` because a legal POSIX path may carry edge
    whitespace, `--type=path` because that is how git itself resolves the key. Any
    non-zero rc is a fault here, not an ABSENT answer — this call asks about a key we
    have just written, so "there is no such key" is not good news about it. That is a
    DIFFERENT taxonomy from `_shield_inherited_excludes`, which reads a key the
    operator may never have set; the two must not be unified. rc 0 carries a fault of
    its own now: a well-formed `-z --show-scope` answer always holds the seam NUL
    between scope and value, so an answer without one is not an answer and degrades
    fail-closed rather than being parsed as a scope. Whatever shape an unmeasured git
    might return lands there or in the unknown-token branch, and both degrade. The two
    reads are also no longer byte-identical in ARGV — `--show-scope` is on this one
    alone, retiring a trap the tests documented — and the seed read must NOT grow it,
    since rc 1 there means ABSENT.

    The comparison is byte-exact and stays that way: `git config` round-trips a path
    verbatim through every hazard this shield has been burned by — edge whitespace,
    an embedded newline, a non-UTF-8 byte, an interior `~` — so loosening it would
    buy nothing and could only mask a real mismatch.
    """
    resolved = git_bytes(
        worktree, "config", "-z", "--show-scope", "--type=path", "--get", "core.excludesFile"
    )
    if resolved.returncode != 0:
        detail = os.fsdecode(resolved.stderr).strip() or f"git exited {resolved.returncode}"
        return f"git would not confirm which excludes file now applies: {detail}"
    scope, sep, rest = resolved.stdout.partition(b"\0")
    if not sep:
        return (
            "git answered the activation check without naming a scope "
            f"({resolved.stdout!r}), so which excludes file applies is unconfirmed"
        )
    effective = rest.split(b"\0", 1)[0]
    if effective == os.fsencode(str(exclude)):
        return None
    shown = os.fsdecode(effective)
    if scope == b"command":
        return (
            "the write succeeded but an ambient command-scope override — a `git -c` "
            "this process was launched inside of, GIT_CONFIG_PARAMETERS, or "
            f"GIT_CONFIG_COUNT — outranks it, so git reads {shown!r} instead and the "
            "shield's patterns never apply"
        )
    if scope == b"worktree":
        return (
            "the write succeeded but worktree scope answers a different value, so git "
            f"reads {shown!r} instead of the path just written and the shield's "
            "patterns never apply"
        )
    if scope in (b"local", b"global", b"system"):
        return (
            "the write succeeded but git still resolves core.excludesFile from "
            f"{os.fsdecode(scope)} scope — the worktree-scoped write is not in force "
            f"at all, so git reads {shown!r} and the shield's patterns never apply"
        )
    return (
        f"the write succeeded but a scope this code does not know, {os.fsdecode(scope)!r}, "
        f"outranks it, so git reads {shown!r} instead and the shield's patterns never apply"
    )


def _worktree_local_exclude(worktree: Path, patterns: Sequence[str]) -> str | None:
    """Shield the just-provisioned tool files from the unit's `git add -A`, in a
    private exclude scoped to THIS worktree.

    SCOPE — the patterns land in `<worktree gitdir>/info/exclude`, activated by
    `git config --worktree core.excludesFile`. Git's only per-repo exclude is
    `$GIT_COMMON_DIR/info/exclude`, so the private file is inert without that key,
    which applies it to this worktree alone — main checkout and siblings untouched.

    LIFETIME — `git worktree remove`/`prune` deletes the per-worktree gitdir, taking
    the exclude and the `config.worktree` pointing at it: the shield expires with
    what it shields.

    The repository-wide `.git/info/exclude` is NEVER written again on any path
    (#384): a refusal SKIPS the shield rather than falling back to it.

    PRICE — `extensions.worktreeConfig` is repo-wide format state a successful shield
    leaves permanently enabled, and git older than 2.20 refuses to access a repository
    carrying it (git-worktree(1)). It is enabled at the LAST possible moment,
    immediately before the activation. The ACTIVATION rolls it back on a non-zero rc,
    on a raise, and on a write that succeeded without taking effect
    (`_shield_verify_activation`); the ENABLE only on the raise, since an rc means git
    declined to write and an unset would remove a concurrent writer's flag. Both are
    gated on this call having set the flag and no sibling worktree depending on it
    (`_shield_undo_extension`).

    Every git call goes through `verify.git_bytes`: the returncode is an ANSWER, not
    a raise, and stdout arrives as BYTES.

    Best-effort in two arms, separate because a fault means the opposite in each:

    - git unqueryable BEFORE GIT HAS ANSWERED AT ALL (not a repo, git missing, a
      timeout or spawn failure on the FIRST `rev-parse` — both `GitError`) is an
      EXPECTED skip: returns None silently. That scope is the whole of it, and
      nothing is DECODED in this arm — git's stdout stays bytes until the tail
      below, because a decode fault is a degrade, not this arm's silent skip (#374).
    - anything AFTER git answered degrades to a returned reason string; only a
      definite ABSENT answer stays silent. Silence is not cosmetic: without the
      exclude the unit's `git add -A` commits the tool files just provisioned.

    The exclude PAYLOAD is bytes end-to-end, so the tail's `UnicodeError` has two
    sources: `os.fsdecode` of git's stdout, Windows-only (#374/#377), and
    `os.fsencode` of a pattern carrying a surrogate POSIX surrogateescape never
    produced.
    """
    # Callers pass POSIX-slash patterns (glob rels via as_posix; config strings as
    # authored); git's exclude is POSIX-slash on every platform, so nothing to fix here.
    try:
        # ONE path per call, never both in one answer. `rev-parse` separates its
        # answers with a newline, a legal BYTE IN A POSIX PATH: asking for both at once
        # mis-split a repo directory carrying one, degrading the shield away *after*
        # provisioning had copied the very files it exists to hide. No NUL-delimited
        # mode to reach for instead — `rev-parse` has no `-z`. A path ENDING in a
        # newline is beyond this parse either way.
        answered = git_bytes(worktree, "rev-parse", "--absolute-git-dir")
        if answered.returncode != 0:
            # Not a repo (rc 128), the expected skip — NOT "a git too old for
            # `--absolute-git-dir`": rev-parse ECHOES an option it does not know and
            # exits 0, so a git predating the flag lands in the version refusal in
            # `_shield_enable_worktree_config` — a degrade, not this silent skip.
            return None
    except GitError:
        # GitError alone is the whole taxonomy here: this `try` wraps ONE git call, and
        # the chokepoint raises a timeout as GitError and a spawn failure as its
        # GitSpawnError subclass — the translated form of the `OSError` this arm once
        # caught.
        return None
    try:
        # The COMMON-DIR probe belongs in THIS try, not the silent one above: once
        # `--absolute-git-dir` has answered, git has identified the repository, so every
        # later fault degrades with a reason instead of skipping the shield silently. No
        # `except` of its own: a non-zero rc returns the reason below, a raise lands in
        # this try's tail — which also catches the `UnicodeError` the `fsdecode` of
        # git's stderr can raise on Windows, hence that read sits inside the guard.
        # The sibling decode in `_shield_undo_extension`'s rollback carries that same
        # guard, for the same reason (#394).
        shared_answer = git_bytes(worktree, "rev-parse", "--git-common-dir")
        if shared_answer.returncode != 0:
            detail = (
                os.fsdecode(shared_answer.stderr).strip()
                or f"git exited {shared_answer.returncode}"
            )
            return (
                f"skipped the git-add shield ({worktree}): git identified the "
                f"repository but could not name its common dir: {detail} — the "
                "provisioned tool files are not shielded from the unit's `git add -A`"
            )
        # fsdecode, so a non-UTF-8 repo path round-trips back to the filesystem instead
        # of faulting; it can still raise on Windows (utf-8/surrogatepass rejects a lone
        # invalid byte), which is why it sits inside this try.
        #
        # removesuffix("\n"), NOT strip() — rev-parse terminates its answer with one
        # newline and every other byte belongs to the path. A BARE repo's common dir IS
        # the repository directory, so one at `…/common ` comes back with its trailing
        # space (`--absolute-git-dir` stays safe: git sanitizes the admin id). Stripping
        # pointed every later step at `…/common`, which does not exist, where `--file
        # <that>/config` reads rc 1, i.e. ABSENT — so the `core.bare = true` refusal was
        # MISSED and the shield made its permanent format change on a bare repository.
        #
        # CRLF is deliberately not absorbed: git writes LF here on every platform, and a
        # path legitimately ending in `\r` is indistinguishable from a CRLF terminator.
        raw_git_dir = os.fsdecode(answered.stdout).removesuffix("\n")
        raw_common = os.fsdecode(shared_answer.stdout).removesuffix("\n")
        if not raw_git_dir or not raw_common:
            # Defensive, and deliberately a REASON rather than a silent skip: git
            # answered. Unreachable with real git — an rc 0 from `rev-parse` always
            # prints a path.
            return (
                f"could not read this worktree's git dirs ({worktree}): "
                f"{raw_git_dir!r}, {raw_common!r}"
            )
        git_dir = Path(raw_git_dir)
        common_dir = Path(raw_common)
        if not common_dir.is_absolute():
            # a PLAIN checkout answers with a relative ".git"; a linked worktree
            # answers with the main repo's absolute .git.
            common_dir = worktree / common_dir
        # resolve BOTH before comparing: --absolute-git-dir is absolute but not
        # canonical, so a symlinked repo path would otherwise read as two
        # different dirs and a main checkout would pass for a linked worktree.
        git_dir, common_dir = git_dir.resolve(), common_dir.resolve()
        if git_dir == common_dir:
            # The main checkout itself: its gitdir IS the common dir, so the only
            # exclude file to write would be the shared one — the #384 bug.
            return (
                f"skipped the git-add shield ({worktree}): not a linked worktree, and the "
                "shield never writes the repository-wide exclude (#384)"
            )
        # ABOVE THE LOCK DELIBERATELY: a repository shared between OS users is refused
        # before anything is created in it, so every user gets the same reason rather
        # than the second one meeting a lock file the first left behind. Safe there
        # because `core.sharedRepository` is static config the tool never writes — no
        # shared mutable state to serialize. A `GitError` from the read hits this tail.
        shared_repository = _shield_shared_repository(worktree, common_dir)
        if shared_repository is not None:
            return shared_repository
        # EVERYTHING BELOW IS ONE TRANSACTION, serialized per repository.
        # `_shield_enable_worktree_config` only PROBES the flag, so two concurrent
        # provisionings both read it absent, both believe they enabled it, and whichever
        # one's activation fails rolls the flag back out from under the other's LIVE
        # shield — its `core.excludesFile` goes inert and its shielded tool files become
        # stageable again mid-run. That flag is the one piece of state two runs share;
        # every other per-run name is keyed on the run id. Concurrent runs in one repo
        # are permitted by design — `cmd_run` has no liveness check and the TUI offers
        # "launch anyway".
        #
        # The span cannot be narrowed to those writes: the enable must stay immediately
        # above the activation, the private exclude must exist before it, and the
        # version + `core.bare`/`core.worktree` gates inside the probe must stay above
        # the seed read — the version gate for its unreadable-answer arm (see
        # `_shield_enable_worktree_config`), the other two because the seed read must
        # not run against a repo they would refuse. So the file write sits inside the
        # locked span.
        #
        # The acquisition's own `OSError` is caught HERE only so the operator is told
        # which step failed: POSIX `flock` blocks indefinitely, but `msvcrt.locking`
        # bounds the wait at ~10 s and then raises, so Windows contention is a real,
        # reportable outcome.
        held = ExitStack()
        try:
            held.enter_context(file_lock(common_dir / _SHIELD_LOCK_NAME))
        except OSError as e:
            return (
                f"skipped the git-add shield ({worktree}): could not take this "
                f"repository's shield lock ({e}) — another bmad-loop run may hold it"
            )
        with held:
            refusal, needs_enable = _shield_enable_worktree_config(worktree, common_dir)
            if refusal is not None:
                return refusal
            exclude = git_dir / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            # Zero bytes is an INTERRUPTED creation (a kill or ENOSPC between the
            # `touch()` and the fill below), not an initialized exclude: read as
            # authoritative it skips the seed below and then points a shadowing
            # `core.excludesFile` at a file missing the operator's own excludes. Sized
            # rather than unlinked on the way out, because no handler runs on a KILL.
            existed = exclude.is_file() and exclude.stat().st_size > 0
            # On creation the operator's own excludes are copied in, because the
            # activation below shadows them (see _shield_inherited_excludes); on a
            # re-provision a non-empty file is authoritative, so the two are idempotent.
            #
            # A COPY FAULT SKIPS THE ACTIVATION: `_shield_inherited_excludes` raises on
            # anything but a definite ANSWER — an unreadable file, or a git that will
            # not say which file applies — and the raise lands in this function's tail,
            # which returns a reason. It raises rather than returning empty
            # because an empty seed plus the activation below is not a lost seed but
            # the operator's global ignores SHADOWED inside this worktree, with `git
            # add -A` staging what they told git to ignore. The raise is above
            # `exclude.touch()`, so no placeholder is left behind.
            #
            # BYTES, never decoded text: an exclude holds path patterns, POSIX paths
            # are arbitrary bytes, and an operator's own file may be in any legacy
            # 8-bit encoding. `str.splitlines()` would also break on \x0b, \x0c, \x1c,
            # \x1d, \x1e and \x85, none of which git treats as a line boundary, so a
            # legitimate pattern carrying one fragments into wrong dedupe keys.
            #
            # SPLIT THE WAY GIT DOES (#472): \n boundaries, with exactly ONE trailing
            # \r trimmed per line. `bytes.splitlines()` is CLOSE but not identical —
            # it also breaks on a LONE \r, which git treats as ordinary content
            # (measured, 2.55.0: `/hidden\rjunk` ignores nothing, while `/hidden\r\n`
            # ignores `hidden` and `/hidden\r\r\n` does not). That difference is not
            # cosmetic here: an operator line carrying an embedded \r fragments, and a
            # fragment byte-equal to a wanted pattern reads as ALREADY PRESENT. Where
            # that fragment sits after the last negation the settled rule below skips
            # the append — the shield then writes a file that does not shield, with no
            # degrade reason, because nothing failed. The mirror direction is benign
            # (a fragmented key only ever costs a duplicate append; last match wins),
            # so this split is chosen for the SKIP direction alone.
            #
            # A trailing b"" (the file ended in \n) rides along unfiltered: no wanted
            # pattern is empty and b"" does not start with b"!", so it is inert in both
            # consumers below.
            existing = exclude.read_bytes() if existed else _shield_inherited_excludes(worktree)
            lines = [ln.removesuffix(b"\r") for ln in existing.split(b"\n")]
            # PRESENT IS NOT THE SAME AS EFFECTIVE (#384). gitignore is LAST MATCH
            # WINS, so a pattern this file already contains can be cancelled by a `!`
            # line below it, and a plain set-membership dedupe then declined to append
            # the shield's own pattern — leaving the provisioned tool files stageable
            # with NO degrade reason at all, because nothing failed. So a pattern may
            # be skipped only where it is GUARANTEED effective: it sits after the LAST
            # negation. No later line can negate it, so the last pattern matching any
            # path it covers is either this one or a positive below it, and both
            # ignore. Anything earlier is appended, which is always safe — the appended
            # copy is last, so it decides.
            #
            # Deliberately CONSERVATIVE rather than exact: the only negation that
            # actually defeats the shield re-includes the pattern's own directory
            # (`!.claude/skills` does it too — it need not repeat the positive's
            # spelling), while `!*.md` below it does not, since git never descends into
            # an excluded directory, and neither does `!/.claude`, since re-including a
            # parent leaves the child matched. Telling those apart is git's matcher, so
            # this appends a duplicate in the harmless cases instead of guessing.
            #
            # `startswith(b"!")` with NO lstrip is git-correct twice over: git does not
            # strip leading whitespace from a pattern, and `\!` escapes a literal
            # leading `!` — both then read as positives here, as they do in git.
            last_negation = max(
                (i for i, line in enumerate(lines) if line.startswith(b"!")), default=-1
            )
            settled = set(lines[last_negation + 1 :])
            # fsencode, the inverse of the fsdecode above: a pattern derived from a real
            # filename round-trips to its exact original bytes. Both sides of the `in`
            # MUST be bytes — with `patterns` left as str every one of them reads as
            # absent and gets re-appended on every re-provision.
            wanted = [os.fsencode(p) for p in patterns]
            new = [p for p in wanted if p not in settled]
            # `not existed` keeps a re-provision that adds no pattern from leaving the
            # config below pointing at a file that was never created.
            if new or not existed:
                # b"\n", not "\n": `bytes.endswith(str)` is a TypeError, and TypeError is
                # not in the tail's except tuple — it would escape a function contracted
                # never to propagate.
                prefix = existing if not existing or existing.endswith(b"\n") else existing + b"\n"
                # atomic_write_bytes, never write_bytes onto `exclude` directly (#375):
                # "wb" TRUNCATES before writing, and this is a read-modify-REWRITE
                # carrying the operator's own excludes in `prefix`, so a short write
                # (ENOSPC) left the file truncated mid-content — losing shield lines —
                # while the degrade reason still said "could not update". A truncation
                # landing on a bare "/" is inert: git strips it to a zero-length
                # pattern that matches nothing, so only the LOST lines matter. The helper
                # rather than a hand-rolled tmp+replace: it fsyncs before the replace
                # and carries the target's mode over, which a bare replace resets.
                # #381's interleaving race is moot here — the file is one worktree's
                # private gitdir, so no two runs share the target — but the atomic
                # write stays for #375, whose fault needs no second writer.
                if not existed:
                    # Create it first: O_CREAT under the umask gives the helper
                    # a mode to carry. `atomic_write_bytes` preserves a mode only
                    # when the target already EXISTS (a fresh one gets mkstemp's
                    # private 0600), so dropping this line would narrow every
                    # private exclude's mode — and git treats an exclude it
                    # cannot read as one that is not there: it warns, exits 0,
                    # and the shield silently protects nothing, with no degrade
                    # reason because the write SUCCEEDED. A fault right after
                    # this leaves an empty exclude, which git treats as absent.
                    exclude.touch()
                atomic_write_bytes(exclude, prefix + b"".join(p + b"\n" for p in new))
            # The PERMANENT repo-format change, deliberately the last-but-one thing
            # this function does. `_shield_enable_worktree_config` probed the gates and
            # reported the write still owed; paying it here is what keeps every degrade
            # above from charging the operator's repo a format change it carries
            # forever for a shield that never applied. Two writes can still set the
            # flag without shielding anything — this enable's own raise and the
            # activation's failure — and each rolls it back. It cannot move BELOW the
            # activation either: `git config --worktree` is what the extension unlocks.
            if needs_enable:
                # BOTH of the chokepoint's failure shapes classified into one value
                # before anything is decided: handling only the rc left a raise (a
                # timeout, a spawn failure) to the tail, which cannot roll anything
                # back, and `git config` can be killed AFTER renaming the new config
                # into place — flag set, no shield ever activated.
                #
                # THE ROLLBACK FIRES ON THE RAISE ONLY, and that asymmetry is
                # deliberate: an rc IS an answer — git refused, the lock file was never
                # renamed into place, there is nothing to undo, and the likeliest cause
                # is `.git/config.lock` contention with the very concurrent writer whose
                # flag an `--unset` would then remove. A raise is NOT an answer, and
                # only the uncertain case may trigger repair; do not "finish" this by
                # rolling back the rc too. `needs_enable` is True on this branch, so
                # `_shield_undo_extension`'s caller-side gate holds by construction.
                rolled_back = ""
                try:
                    enabled = git_bytes(worktree, "config", "extensions.worktreeConfig", "true")
                    enable_fault = (
                        None
                        if enabled.returncode == 0
                        else os.fsdecode(enabled.stderr).strip()
                        or f"git exited {enabled.returncode}"
                    )
                except GitError as e:
                    enable_fault = str(e)
                    rolled_back = _shield_undo_extension(worktree, git_dir, common_dir)
                if enable_fault is not None:
                    return (
                        f"could not enable extensions.worktreeConfig ({worktree}): "
                        f"{enable_fault} — the provisioned tool files are not shielded "
                        f"from the unit's `git add -A`{rolled_back}"
                    )
            # LAST, after the file it names exists: git reads core.excludesFile lazily,
            # but a config pointing at a file a fault above left unwritten would be a
            # shield that silently excludes nothing.
            #
            # ONE rollback covering EVERY way this step can fail to leave a working
            # shield. `git_bytes` fails two ways — a non-zero rc (git refused) and a
            # RAISE (a timeout, or a spawn failure as its GitSpawnError subclass) — and
            # a third outcome is not a failure at all: a write that succeeds without
            # taking effect (`_shield_verify_activation`, below). So the `try` spans the
            # write AND the verification, every shape converges on one `fault` string
            # before anything is decided, and rc 0 is no longer an exit from this block.
            # The rule: confirm the POST-CONDITION rather than enumerate the ways the
            # call in front of you can go wrong.
            #
            # The rollback exists because the enable one line above is a PERMANENT
            # repo-format change, and the guarantee this code owes (docstring,
            # CHANGELOG) is that the flag outlives a failed shield
            # only where a rollback was DECLINED or could not be made, and the reason
            # says which. `needs_enable` gates it — a safety property, not a
            # micro-optimization, and see `_shield_undo_extension` for the second gate
            # the callee adds: `needs_enable` records only what the PROBE saw, so it
            # cannot tell "we enabled it" from "we and a concurrent run both thought
            # we did".
            try:
                activated = git_bytes(
                    worktree, "config", "--worktree", "core.excludesFile", str(exclude)
                )
                fault = (
                    None
                    if activated.returncode == 0
                    else os.fsdecode(activated.stderr).strip()
                    or f"git exited {activated.returncode}"
                )
                if fault is None:
                    # An rc 0 means the value was WRITTEN, not that it is in
                    # FORCE — `command` scope outranks `worktree` and is fed by
                    # the environment we were launched with. Verified INSIDE this
                    # same `try` and above the one decision below, so the
                    # verification's own failure shapes reach the existing
                    # rollback instead of growing a second one.
                    fault = _shield_verify_activation(worktree, exclude)
            except GitError as e:
                # Deliberately NOT left to the tail, which cannot roll the flag back: a
                # GitError from EITHER call in this block means what a refusal means —
                # the shield is not in force. Putting this except inside the `try` is
                # what extends that to the verification's own fault. The tail's GitError
                # guard stays load-bearing for the seed read above, so this narrows what
                # reaches it rather than bypassing it.
                fault = str(e)
            if fault is not None:
                if needs_enable:
                    fault += _shield_undo_extension(worktree, git_dir, common_dir)
                return f"could not activate the worktree git exclude ({worktree}): {fault}"
    # GitError is every fault a chokepoint git call can raise here — a timeout, or a
    # spawn failure as its GitSpawnError subclass. OSError and RuntimeError cover the
    # mkdir and read/write faults plus `.resolve()`'s pre-3.13 symlink loop, which
    # raises RuntimeError rather than OSError.
    #
    # UnicodeError, not UnicodeDecodeError, and NOT for the exclude file — that payload
    # is bytes end-to-end. What is left is the `os.fsdecode` of git's stdout
    # (Windows-only) and the `os.fsencode` of a pattern carrying a surrogate POSIX
    # surrogateescape never produced: ENCODE or DECODE depending on which, hence the
    # shared base class, and still far short of ValueError-broad.
    #
    # TypeError is deliberately absent: a str/bytes mixup on the payload path is a
    # programming error, and letting it crash beats reporting it as an operator's
    # degraded shield once per run.
    except (GitError, OSError, RuntimeError, UnicodeError) as e:
        return f"could not update the worktree-local git exclude ({worktree}): {e}"
    return None


def _copy_skills(project: Path, trees: Sequence[str], force: bool) -> bool:
    """Install the bundled bmad-loop-* skills into each project skill tree.

    A skill directory that already exists is skipped unless ``force`` (so the
    BMAD installer's copy or local edits are never clobbered silently). Returns
    True if any skill was skipped because it already existed.
    """
    root = skills_root()
    skipped_any = False
    for tree in trees:
        tree_dir = project / tree
        # This loop rmtree's under `force` and writes unconditionally, and its
        # `_copy_traversable` call passes neither `worktree` nor `repo_root`, so
        # both of that helper's containment legs are inert here by construction.
        # The containment check therefore has to live at this level. Not folded
        # into `_copy_traversable`'s own guards on purpose: passing `worktree=`
        # would also force no-clobber and switch per-entry OSError to degrade,
        # and `init` must fail loudly on a write it cannot complete.
        #
        # Raises rather than skipping: a skipped tree leaves the install missing
        # the skills every later session dispatches, and an `init` that prints
        # `init complete` and exits 0 over that is an unattended-setup trap. Same
        # severity as `_register_hooks`' refusal, which already fails the install.
        if not _confined_to(tree_dir, project):
            raise ProfileError(f"skill tree does not resolve inside the project: {tree_dir}")
        installed: list[str] = []
        skipped: list[str] = []
        for skill in MODULE_SKILLS:
            dst = tree_dir / skill
            if dst.exists() and not force:
                skipped.append(skill)
                continue
            if dst.exists():
                shutil.rmtree(dst)
            _copy_traversable(root.joinpath(skill), dst)
            installed.append(skill)
        parts: list[str] = []
        if installed:
            parts.append(f"installed {', '.join(installed)}")
        if skipped:
            parts.append(f"skipped {', '.join(skipped)} (exist)")
            skipped_any = True
        print(f"  skills -> {tree}/: {'; '.join(parts) if parts else 'nothing to do'}")
    return skipped_any


def _warn_if_policy_tracked(project: Path) -> None:
    """One-time migration hint: a .gitignore entry does not untrack an
    already-committed policy.toml, so repos initialized before the file was
    gitignored keep sharing it (and this machine's [mux] backend choice) until
    the dev runs `git rm --cached` once. Best-effort — not a repo, or no git,
    means nothing to warn about."""
    try:
        tracked = (
            git_bytes(
                project,
                "ls-files",
                "--error-unmatch",
                ".bmad-loop/policy.toml",
                timeout_s=10,  # the pre-#390 bound: a hint must not stall init
            ).returncode
            == 0
        )
    except GitError:
        return
    if tracked:
        print(
            "  note: .bmad-loop/policy.toml is tracked by git; run "
            "`git rm --cached .bmad-loop/policy.toml` once to stop sharing it "
            "(your local copy is kept)"
        )


def install_into(
    project: Path,
    clis: Sequence[str] = ("claude",),
    *,
    skills: bool = True,
    force_skills: bool = False,
) -> int:
    project = project.resolve()
    try:
        available = load_profiles(project)
        profiles = []
        for name in clis:
            key = ALIASES.get(name, name)
            if key not in available:
                raise ProfileError(
                    f"unknown CLI profile: {name!r} (available: {sorted(available)})"
                )
            profiles.append(available[key])
    except ProfileError as e:
        print(f"FAIL: {e}")
        return 1

    bmad_loop_dir = project / ".bmad-loop"
    policy_path = bmad_loop_dir / "policy.toml"
    gitignore = project / ".gitignore"
    # 0. confinement, before the FIRST write (#771). `_register_hooks` and
    # `_copy_skills` guard their own destinations, but these three were written
    # through whatever link sat at the name — a `.bmad-loop` or `.gitignore`
    # symlink (a junction on Windows) out of the tree, or a dangling `policy.toml`
    # link that fails `is_file()` below and is then written through. Checked up
    # front, not at each write, so a refusal leaves no hook config or skills behind
    # either. Strictly-below is right for all three: none may BE the project root —
    # a `.bmad-loop` resolving to the root would drop policy.toml at top level, and
    # the other two are files, which the root never is. An in-project link still
    # passes and is written through, as before.
    for target in (bmad_loop_dir, policy_path, gitignore):
        if not _confined_to(target, project):
            print(f"FAIL: init target escapes the project: {target}")
            return 1
    bmad_loop_dir.mkdir(parents=True, exist_ok=True)

    # 1. per-CLI hook registration
    for profile in profiles:
        if _register_hooks(project, profile) != 0:
            return 1
    if any(not profile.hookless for profile in profiles):
        _warn_unsafe_relay_path()

    # 3. bundled skills into each CLI's skill tree (deduped: codex+gemini share
    #    .agents/skills)
    skills_skipped = False
    if skills:
        trees = list(dict.fromkeys(p.skill_tree for p in profiles))
        try:
            skills_skipped = _copy_skills(project, trees, force_skills)
        except ProfileError as e:
            print(f"FAIL: {e}")
            return 1

    # 4. policy template
    if policy_path.is_file():
        print("  policy exists, leaving untouched")
    else:
        # write_text, not atomic_write_text: #379 is about a truncating REWRITE of
        # contents someone owns, and this branch only runs when no regular file is
        # there — a short write loses nothing but our own template, and the torn
        # TOML fails loudly at the next policy load. atomic_write_text would also
        # mint the new file mkstemp's 0600 instead of the umask default, a mode
        # change nothing asked for.
        policy_path.write_text(POLICY_TEMPLATE, encoding="utf-8")
        print(f"  policy written: {policy_path}")

    # 5. gitignore generated/machine-local state: per-run state (.bmad-loop/runs/),
    # the game-engine plugins' rebuildable caches, e.g. the per-worktree Unity
    # Library (.bmad-loop/cache/), and the policy file itself — policy.toml is
    # per-machine-per-repo (it carries this machine's [mux] backend choice, and
    # the TUI settings editor rewrites it), so it must never travel to teammates.
    existing = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
    have = set(existing.splitlines())
    to_add = [
        line
        for line in (
            ".bmad-loop/runs/",
            ".bmad-loop/cache/",
            ".bmad-loop/policy.toml",
            f"{RENDER_DIR_REL}/",
        )
        if line not in have
    ]
    if to_add:
        # An append, never a replace: it keeps the operator's file mode and an
        # in-project link a link. Opened by its resolved name, the one step 0 confined.
        with gitignore.resolve().open("a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write("\n".join(to_add) + "\n")
        for line in to_add:
            print(f"  gitignored: {line}")
    _warn_if_policy_tracked(project)

    if skills_skipped:
        print("  some skills already present; re-run with --force-skills to overwrite")

    print(
        "init complete. One-time setup before `bmad-loop run` — spawned "
        "sessions cannot answer first-run dialogs, and a pending dialog reads "
        "as a session timeout:"
    )
    for profile in profiles:
        if profile.first_run_note:
            print(f"  {profile.name}: {profile.first_run_note}")
    return 0


def __getattr__(name: str):
    # `provision_worktree` now lives in `worktree_flow` (issue #244 F-9a): the
    # runtime control loop must not import the installer. It is re-exported here
    # lazily — a module-level `from .worktree_flow import provision_worktree` would
    # form an import cycle (worktree_flow imports installer helpers from this
    # module), so resolve it on first attribute access, once both modules exist.
    if name == "provision_worktree":
        from .worktree_flow import provision_worktree

        return provision_worktree
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
