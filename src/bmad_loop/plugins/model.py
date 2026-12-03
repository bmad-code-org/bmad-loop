"""Data model for the bmad-loop plugin system.

A plugin extends the orchestrator without touching the core loop. Every plugin
is a ``plugin.toml`` manifest (metadata, declarative out-of-process hooks, a
settings schema, optional in-process Python). Data-only plugins need no code.

This module holds the immutable shapes the manifest parses into plus the
``Plugin`` base class that a trusted in-process plugin subclasses. It mirrors
the proven dataclass-as-data style of ``engines/plugin.py`` and
``adapters/profile.py`` — parsing/validation lives in ``manifest.py``,
discovery in ``loader.py``, trust in ``trust.py`` and aggregation in
``registry.py``. Nothing here reaches into the run loop; the hook bus that
calls into a plugin is wired in a later phase.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from .context import HookContext
    from .grants import Verdict

# The framework's current plugin-API version. A manifest declares the api_version
# it was written against; the loader compares it against SUPPORTED_API. Bumping
# this set (never removing without a major) is how the API evolves.
API_VERSION = 1
SUPPORTED_API: frozenset[int] = frozenset({1})

# Permitted [[settings]] kinds. "select" carries an options list; the rest are
# scalars. Kept deliberately small — the settings pillar (Phase 1) maps these to
# widget hints.
SETTING_TYPES = {"bool", "int", "float", "str", "select"}

# Stages at which a plugin-provided workflow may inject an extra agent session
# (Phase 4). Deliberately small + conservative: all fire *inside* the unit's
# live worktree with the dev/review work already on disk, so an injected session
# sees the real tree. post_review_result fires only when the orchestrator review
# loop actually runs (review.trigger="recommended" skips it on most stories);
# pre_commit_gate fires unconditionally just before commit on every path —
# review, skip, and budget-rescue alike — so a gate session evaluates the exact
# tree about to commit. Other stages either lack a worktree (run-boundary) or
# run after teardown (post_story restores the main checkout), so a session there
# would target the wrong tree — they are intentionally excluded.
WORKFLOW_STAGES = frozenset({"post_dev_phase", "post_review_result", "pre_commit_gate"})

# Roles a workflow session may run as — the engine's two adapters. A workflow
# names one so it reuses that role's resolved adapter config (model, timeout).
WORKFLOW_ROLES = frozenset({"dev", "review"})

# Where a manifest was discovered, in overlay precedence order. Recorded so the
# loader can treat an api_version mismatch as a hard error for builtins but a
# skip-with-warning for third-party plugins.
PLUGIN_SOURCES = ("builtin", "entry_point", "project")


class PluginError(Exception):
    """Raised on a malformed manifest, an unknown plugin, or an unsupported
    builtin api_version. Mirrors ProfileError."""


@dataclass(frozen=True)
class HookSpec:
    """A declarative, out-of-process hook bound to a lifecycle stage.

    ``stage`` is the ``[hooks.<stage>]`` table key. ``cmd`` is a shell command
    template that may use ``{scripts}`` (expanded to the plugin's script dir).
    A ``blocking`` hook's non-zero exit vetoes the unit (defer); a non-blocking
    hook is advisory (logged). Stage names are not validated here — the stage
    map is owned by the hook bus, wired in a later phase.
    """

    stage: str
    cmd: str = ""
    timeout_sec: int = 120
    blocking: bool = False
    # Blocking-hook failure policy. fail_open (default): a hook *error* (timeout,
    # missing interpreter) lets the run survive; only a clean non-zero exit
    # vetoes. fail_closed: any failure vetoes (defer). Consumed by the bus later.
    fail_closed: bool = False


@dataclass(frozen=True)
class SettingSpec:
    """One plugin-contributed setting, consumed by the settings pillar.

    The vocabulary intentionally matches the core settings ``_Field``: a key, a
    kind, a default, help text, and (for ``select``) an options list plus
    optional numeric bounds. Stored under ``[plugins.<name>]`` in policy.toml.
    """

    key: str
    type: str
    default: Any = None
    help: str = ""
    options: tuple[str, ...] = ()
    label: str = ""
    min: int | None = None
    max: int | None = None


@dataclass(frozen=True)
class WorkflowSpec:
    """A plugin-provided workflow: an extra agent session injected at a lifecycle
    stage (the ``[provides]`` surface, implemented in Phase 4).

    A workflow is the conservative form of custom orchestration the plan settled
    on — no new pipeline stage, just an extra session run through the engine's
    generic ``_run_session`` path at an allowlisted ``stage`` (see
    WORKFLOW_STAGES). ``role`` selects which adapter runs it (WORKFLOW_ROLES);
    ``prompt`` is the agent prompt template, expanding ``{story_key}``,
    ``{unit_ref}`` (ticket ref, story spec, or unit key), ``{run_id}``, and
    ``{scripts}`` (the plugin's script dir). A ``blocking``
    workflow whose session does not complete defers the unit (it routes through
    the engine's existing defer primitive); a non-blocking one is advisory.

    Settings overlay (manifest value is the default; a setting tunes it per run):
    a plugin's resolved settings can override two of these fields by naming
    convention, read in ``PluginRegistry.workflows_for``/``workflow_stages``:

      * ``<name>_enabled`` (bool) — when explicitly ``false``, the step is
        dropped entirely (no session injected, the stage falls out of the O(1)
        injection guard if every step there is off).
      * ``<name>_blocking`` (bool) — overrides this spec's ``blocking`` flag,
        flipping the advisory/defer behaviour without editing the manifest.

    ``<name>`` is this workflow's ``name``; declare matching ``[[settings]]`` so
    operators can flip them from ``[plugins.<plugin>]`` in policy.toml. Absent
    settings preserve the manifest values exactly — a plugin that declares none
    is byte-identical to a plugin system without the overlay.
    """

    name: str
    stage: str
    role: str = "dev"
    prompt: str = ""
    blocking: bool = False


@dataclass(frozen=True)
class PythonSpec:
    """Optional in-process module. Its presence makes the plugin trust-gated:
    a builtin's module is imported only when the plugin is in ``[plugins]
    enabled``; a project plugin's only under an operator content grant, and then
    compiled from the granted bytes of its verified snapshot (see ``registry``).

    ``module`` is a plugin-relative file (resolved against the plugin's script
    dir); ``cls`` is the ``Plugin`` subclass to instantiate (defaults to
    ``Plugin``).
    """

    module: str
    cls: str = "Plugin"


@dataclass(frozen=True)
class PluginManifest:
    """A parsed ``plugin.toml``. Immutable; the single inter-module contract.

    ``scripts_dir`` is the plugin's on-disk directory (its ``{scripts}`` root),
    set by the loader. ``source`` records discovery origin (see PLUGIN_SOURCES).
    """

    name: str
    version: str = "0.0.0"
    api_version: int = API_VERSION
    description: str = ""
    author: str = ""
    hooks: tuple[HookSpec, ...] = ()
    settings: tuple[SettingSpec, ...] = ()
    python: PythonSpec | None = None
    # custom orchestration items a plugin contributes: extra agent sessions
    # injected at a lifecycle stage (parsed from [workflows.<name>] tables).
    workflows: tuple[WorkflowSpec, ...] = ()
    # extra gitignored paths to seed into a per-unit worktree, mirroring the
    # engine plugin (seed_files = literal project-relative paths, seed_globs =
    # patterns expanded against the main repo). Consumed by worktree priming.
    seed_files: tuple[str, ...] = ()
    seed_globs: tuple[str, ...] = ()
    # ordering across plugins at a shared stage: lower runs first, then load order.
    priority: int = 0
    # the plugin's hooks (declarative and [python]) write nothing a verify pass
    # reads: a dispatch leaves a `[verify] reuse_unchanged` token intact. False
    # (the default) voids it on every dispatch (decline `plugin-hook`).
    read_only: bool = False
    scripts_dir: str = ""
    source: str = "project"

    def render(self, template: str) -> str:
        """Expand ``{scripts}`` in a command template to this plugin's dir."""
        return template.replace("{scripts}", self.scripts_dir)

    def hook_for(self, stage: str) -> HookSpec | None:
        for hook in self.hooks:
            if hook.stage == stage:
                return hook
        return None

    def setting_defaults(self) -> dict[str, Any]:
        return {s.key: s.default for s in self.settings}

    def workflows_for(self, stage: str) -> tuple[WorkflowSpec, ...]:
        return tuple(w for w in self.workflows if w.stage == stage)


class Plugin:
    """Base class for a trusted in-process plugin.

    A ``[python]`` manifest names a subclass; the registry instantiates it with
    the parsed manifest and the plugin's resolved settings (defaults overlaid by
    ``[plugins.<name>]`` in policy.toml). Hook-dispatch methods are added when
    the bus is wired in a later phase — for now the base simply carries context,
    so a folder-dropped plugin that is enabled can be constructed and inspected
    without yet being able to affect a run.

    Subclasses MUST NOT do expensive or side-effecting work in ``__init__``;
    construction happens at registry build time and a raised exception disables
    the instance (failure isolation).

    Hook dispatch: the bus calls ``hook(stage, ctx)``, which routes to an
    ``on_<stage>(ctx)`` method if the subclass defines one (else a no-op). A
    handler observes ``ctx`` (read-only fields), mutates the whitelisted
    ``proposed_*`` fields / ``ctx.shared``, and/or calls ``ctx.veto(action,
    reason)``. Set the class attribute ``fail_closed = True`` to make a raised
    exception veto (defer) the unit instead of failing open.
    """

    # opt-in: a handler raising disables the instance either way (failure
    # isolation); fail_closed additionally vetoes (defers) the current unit.
    fail_closed: bool = False

    def __init__(self, manifest: PluginManifest, settings: dict[str, Any]):
        self.manifest = manifest
        self.settings = settings

    @property
    def name(self) -> str:
        return self.manifest.name

    def validate(self, policy: Any) -> None:
        """Self-validate the plugin's resolved settings against the run policy.

        Called once at registry-build time (before any stage fires). A plugin
        raises ``PluginError`` here to reject an incompatible configuration —
        e.g. a coupling between a plugin setting and a core policy field that a
        flat per-key schema can't express (the engine plugin's
        editor_mode↔scm.isolation coupling). This is a deliberate config
        rejection, not a plugin bug, so the registry lets it propagate and the
        run fails fast rather than being isolated out. The default is a no-op."""

    def validate_project(self, policy: Any, project: Path) -> None:
        """Self-validate against the run policy and the selected BMAD ``project`` —
        the one ``PluginRegistry.validate`` calls. Override this when the check reads
        the project tree: ``project`` is the run's project, never the process cwd.
        The default delegates to :meth:`validate`, so a plugin that overrides only
        ``validate`` keeps working unchanged; an override here must not call back
        into ``validate_project`` from ``validate``."""
        self.validate(policy)

    def hook(self, stage: str, ctx: "HookContext") -> None:
        """Route a stage to its ``on_<stage>`` handler, if defined. The bus wraps
        this call for failure isolation, so a subclass handler may raise freely."""
        handler = getattr(self, f"on_{stage}", None)
        if handler is not None:
            handler(ctx)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<Plugin {self.manifest.name!r} v{self.manifest.version}>"


@dataclass(frozen=True)
class LoadedPlugin:
    """A manifest plus its trust/resolution outcome, as the registry holds it.

    ``instance`` is a constructed ``Plugin`` for a trusted ``[python]`` plugin
    (an enabled builtin, or a granted project plugin); ``None`` for a
    data-only/declarative plugin, an untrusted or refused one, or one whose
    construction raised. ``disabled`` marks an instance that errored and was
    isolated out.

    ``verdict`` is the gate's decision (`grants.classify`) for a registry-built
    plugin; ``None`` only for one constructed in memory (tests), which counts as
    active. ``live_dir`` is the discovered dir of a granted plugin whose
    ``manifest.scripts_dir`` now points at its verified snapshot.

    `active` is THE predicate every consumer reads — the bus, workflows, seeds.
    Consumers never re-derive trust from ``manifest.source``.
    """

    manifest: PluginManifest
    instance: Plugin | None = None
    trusted: bool = True
    disabled: bool = False
    error: str = ""
    # the plugin's resolved settings: manifest defaults overlaid by the
    # ``[plugins.<name>]`` policy table. The same dict the instance was built
    # with; the bus reads it for the declarative-hook ``BMAD_LOOP_SETTING_*`` env.
    settings: dict[str, Any] = field(default_factory=dict)
    verdict: Verdict | None = None
    live_dir: str = ""

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def active(self) -> bool:
        """Whether anything of this plugin may run: its verdict is active and it
        was not left untrusted (an un-enabled builtin ``[python]`` is wholly
        inert). A construct error keeps it active — its declarative hooks are
        out-of-process and independent of the module that failed."""
        return verdict_admits(self.verdict) and self.trusted

    @property
    def live_instance_or_declarative(self) -> bool:
        """Active, and either codeless or with its in-process instance built —
        the gate for workflows and seeds, which follow the module's fate."""
        return self.active and (self.manifest.python is None or self.instance is not None)


def verdict_admits(verdict: Verdict | None) -> bool:
    """Whether a trust verdict lets its plugin take part at all: no verdict (a
    registry built without the gate) or an active one. THE active-set rule —
    `LoadedPlugin.active` reads it, and so does the static, exec-free walk
    (`registry.static_workflow_roles`) that only has `preflight` verdicts, so the
    two cannot drift. A registry-built ``trusted=False`` only ever co-occurs with
    a REFUSED/UNENABLED verdict, which this already rejects."""
    return verdict is None or verdict.active


# re-exported by manifest.py for parser convenience
__all__ = [
    "API_VERSION",
    "SUPPORTED_API",
    "SETTING_TYPES",
    "WORKFLOW_STAGES",
    "WORKFLOW_ROLES",
    "PLUGIN_SOURCES",
    "PluginError",
    "HookSpec",
    "SettingSpec",
    "WorkflowSpec",
    "PythonSpec",
    "PluginManifest",
    "Plugin",
    "LoadedPlugin",
    "verdict_admits",
]
