"""bmad-loop command line interface."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from functools import partial
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any

from . import (
    __version__,
    bmadconfig,
    decisions,
    deferredwork,
    devcontract,
    envvars,
    events,
    frontmatter,
    gates,
    initiativechain,
    install,
    machine,
    multirepo,
    operatoractions,
)
from . import policy as policy_mod
from . import (
    resolve,
    runs,
    runsetup,
    skill_locate,
    sprintstatus,
)
from . import stories as stories_mod
from . import (
    ticketlayout,
    ticketmodel,
    tickets_source,
    ticketstore,
    tickettree,
    usagereset,
    verify,
    workerrun,
    worksource,
)
from .adapters.base import USAGE_LIMIT_BLOCKED, USAGE_LIMIT_WAIT

# Re-exported for the test suite, which stubs `_platform_preflight` with
# `cli.Finding(...)`; no longer referenced within this module (the preflight body
# moved to runsetup), so it needs the pin or ruff F401 autofix would drop it.
from .checks import Finding  # noqa: F401 — re-export
from .checks import ValidationReport
from .coordinator import (
    WorkerRecord,
    unsettled_parallel_units,
    usage_limit_drain,
    usage_limited_workers,
)

# The --json document builders live in documents.py (the library-level projection
# layer a non-CLI frontend imports). The schema constants are re-exported rather
# than used here — `cli.STATUS_SCHEMA_VERSION` and friends are the published names
# consumers and tests already resolve — so each carries a noqa: without it ruff
# F401 autofixes the re-export away and every `cli.*_SCHEMA_VERSION` reference
# breaks. Keep the noqa when adding a command.
from .documents import CLEAN_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import CLEANUP_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import CONFIRM_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import DECISIONS_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import LIST_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import PLUGINS_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import STATUS_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import VALIDATE_SCHEMA_VERSION  # noqa: F401 — re-export
from .documents import (
    clean_document,
    cleanup_document,
    confirm_document,
    decisions_document,
    list_document,
    plugins_document,
    run_token_totals,
    status_document,
    validate_document,
)
from .engine import Engine, _publication_refusal
from .escalation import (
    HOOK_CHANNEL_SILENT_PREFIX,
    USAGE_LIMIT_REASON_PREFIX,
    cleared_pause_escalation_keys,
    critical_session_reason,
    display_critical_reason,
    display_pause_reason,
    resume_skipped_escalation_keys,
)
from .journal import Journal, load_state, save_state, state_lock
from .model import (
    PAUSE_EPIC_BOUNDARY,
    PAUSE_ESCALATION,
    PAUSE_WORKER_DRAIN,
    PauseSnapshot,
    Phase,
    RunState,
    StoryTask,
    phase_label,
    worked_cell,
)
from .platform_util import (
    MAX_SEGMENT,
    LockUnavailableError,
    atomic_write_text_confined,
    resolve_or_lexical,
    walk_files_unlinked,
)
from .process_host import ProcessHostError, get_process_host

# The run-composition helpers now live in runsetup.py (the library layer a non-CLI
# frontend imports). They are re-exported under their historical private names —
# used within this module (validate/mux/sweep/resume) and monkeypatched as
# `cli.<name>` by the test suite — so the seams stay importable here. Each is
# genuinely referenced below, so no noqa is needed (an unused-import pin would
# itself trip RUF100); a future caller-less re-export would need a `noqa: F401`
# pin. Written without the leading hash on purpose: ruff scans comment TEXT for
# directives, so spelling one out in prose is read as a real (and malformed) one.
from .runsetup import ROLES
from .runsetup import make_adapters as _make_adapters
from .runsetup import mux_reason_label as _mux_reason_label
from .runsetup import platform_preflight as _platform_preflight
from .skill_locate import SkillScope
from .stories_engine import StoriesEngine
from .sweep import (
    DW_ID_RE,
    SEVERITY_ORDER,
    SWEEP_OVERRIDE_KEYS,
    TRIAGE_KEY_RE,
    SweepEngine,
    TriageArtifact,
    adopt_marker_path,
    decimal_digits_key,
    increment_decimal_digits,
    read_triage_artifact,
    resolve_sweep_override,
    select_entries,
    triage_artifact_path,
    triage_attempt_id,
    validate_triage,
)
from .tickets_engine import TicketsEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    # Type-only: annotate the profile-lookup map without a module-level adapter
    # import (cli.py imports the adapter package lazily inside functions).
    from .adapters.profile import CLIProfile
    from .plugins import GrantSet

POLICY_FILE = policy_mod.POLICY_FILE


class ExitCode(IntEnum):
    """The process exit codes ``main()`` contracts — names for the released numbers.

    ``rc`` is a released contract, so these values do not move; the enum just gives
    the existing numbers a name at their use sites. Being an ``IntEnum`` it returns
    from ``main()`` (``-> int``) and reaches ``sys.exit`` transparently.

    - ``OK`` — a command handler returned success (``args.func`` returns it, not
      ``main`` directly).
    - ``FAILURE`` — a typed error surfaced to the dispatch tail, or the broad
      backstop caught an unexpected exception; both print ``error: …`` to stderr.
    - ``USAGE`` — an argparse usage error (unknown subcommand, bad flag). argparse
      raises ``SystemExit(2)`` before dispatch, so this names its number rather than
      being returned here. A handler returns it for a flag combination argparse
      cannot express (`resolve --abandon` with `--resume`/`--no-resume`).
    - ``INTERRUPTED`` — Ctrl+C (SIGINT) escaped ``main()`` outside ``engine.run()``
      (config load, engine construction, a handler with no run loop). 130 = 128 +
      SIGINT(2), the shell's conventional code for an interrupt; uncaught this path
      already reached 130 (CPython re-raises SIGINT) but as a bare traceback, so
      ``main()`` catches it for a clean one-line exit at the same code. The in-run
      interrupt converts to a clean ``RunStopped`` (``engine.py``) and never reaches
      here — a Ctrl+C during a run stays rc 0.

    Codes ``3``-``129`` and ``131+`` are intentionally absent until a consumer needs one.
    """

    OK = 0
    FAILURE = 1
    USAGE = 2
    INTERRUPTED = 130


def _project(args: argparse.Namespace) -> Path:
    """The project root every handler works from, canonicalized.

    Degrades rather than fails when the OS cannot canonicalize it — see
    :func:`platform_util.resolve_or_lexical` for the decision and its bounds. This
    is called from ``main()`` before dispatch, so a raise here takes out every
    subcommand at the backstop, ``diagnose`` and ``validate`` included (#552)."""
    return resolve_or_lexical(args.project)


def _policy_path(project: Path) -> Path:
    return project / POLICY_FILE


def _configure_mux(project: Path) -> None:
    """Install the policy ``[mux] backend`` choice into the multiplexer seam, and
    point this process at the project's multiplexer registry root.

    The single configuration point, called from ``main()`` before dispatch so
    every mux consumer — including probe/diagnose/attach/stop, which never load
    policy themselves — selects under the persisted choice. Tolerant of a broken
    policy file: diagnostics must keep working on a misconfigured host, and the
    commands that need policy re-load it loudly themselves.

    The registry export belongs *here*, and not at backend construction, for two
    reasons this is the only place that satisfies at once: it is the last point
    that still knows the project (``--project`` has been parsed, no handler has
    run) and it precedes every psmux spawn in the process, the ctl session the
    TUI mints included. Backend construction knows neither — a factory takes no
    arguments, and ``detect_multiplexers`` builds every registered backend for a
    diagnostic table, which must not move a registry as a side effect.
    ``runs.export_psmux_registry_root`` never raises, on the same
    keep-diagnostics-working rule as the policy read above.

    It also *overrides* an ambient ``PSMUX_DATA_DIR`` rather than honouring it —
    the root is derived, so that two processes given one project cannot
    disagree about where its sessions live (the full argument is in that
    function) — unless policy ``[mux] honor_ambient_psmux_data_dir`` says the
    operator's value is a persistent pin (#729). Overriding an operator's variable silently is how someone loses an
    hour to `psmux ls` showing nothing, so it is said once, here, at the only
    point that runs ahead of every command. stderr, not stdout: the ``--json``
    contract is one object on stdout and nothing else, and this is the
    ``unverifiable_pid`` precedent."""
    from .adapters.multiplexer import MultiplexerError, configure_multiplexer, get_multiplexer

    path = _policy_path(project)
    try:
        # Incidental, and ahead of every command: the command's own load reports a
        # deprecation (validate as a finding, everything else on stderr), once.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", policy_mod.PolicyDeprecationWarning)
            mux_policy = policy_mod.load(path).mux
    except (policy_mod.PolicyError, OSError):
        mux_policy = policy_mod.MuxPolicy()
    configure_multiplexer(mux_policy.backend or None, origin=path)
    # Automatic selection probes availability before returning its cached
    # instance. Give that probe the derived root first: psmux's version probe
    # reaches `_run`, which must reject an empty/relative ambient value, and a
    # failed probe stays cached for this process. The override is temporary in
    # every arm: the ambient value is restored before the real export, which is
    # the last reader of it.
    # The gate asks only the seam's `has_registry_namespace()` question. Ceiling,
    # named: an out-of-tree backend that namespaces through some other variable
    # still sees this export, because the seam has no finer question. Adding one
    # for a backend that does not exist yet is not worth expanding the seam;
    # `bmad-loop mux` discloses the root either way.
    ambient = os.environ.get(runs.PSMUX_DATA_DIR)
    try:
        probe_root = str(runs.mux_registry_root(project))
    except (runs.StateRootError, OSError, RuntimeError):
        probe_root = None
    if probe_root is not None:
        os.environ[runs.PSMUX_DATA_DIR] = probe_root
    try:
        namespaced = get_multiplexer().has_registry_namespace()
    except MultiplexerError:
        # A backend that cannot even be selected runs no verb, so there is
        # nothing to point anywhere; diagnostics keep working.
        return
    finally:
        # Undone on EVERY arm, the psmux one included, because the export below
        # is the last reader of the operator's own value. Restore only the
        # namespace-less arms and `export_psmux_registry_root` reads the derived
        # root back as the displaced one, finds it equal to what it is about to
        # write, and skips `note_displaced_registry` — so a machine that had an
        # absolute `PSMUX_DATA_DIR` before the upgrade keeps its pre-upgrade
        # sessions in a registry `legacy_registries` can no longer name, and
        # cleanup reports a clean machine while their coding processes run on.
        if probe_root is not None:
            if ambient is None:
                os.environ.pop(runs.PSMUX_DATA_DIR, None)
            else:
                os.environ[runs.PSMUX_DATA_DIR] = ambient
    if not namespaced:
        return
    root = runs.export_psmux_registry_root(
        project, honor_ambient=mux_policy.honor_ambient_psmux_data_dir
    )
    if root is not None:
        # An honoured value is the operator's own stated preference, so it gets
        # no note; `bmad-loop mux` still says which source won.
        if ambient is not None and ambient != root:
            owner = (
                # No promise that the registry is left untouched: a session tagged
                # as this project's there is still swept (`prune_sessions`,
                # `kill_displaced_session`), so the note says only whose the rest is.
                f"is {runs.FOREIGN_REGISTRY}: {runs.FOREIGN_REGISTRY_HINT}"
                if runs.foreign_registry_root(ambient, project)
                else "is left for your own sessions"
            )
            print(
                f"note: using bmad-loop's own psmux registry {root} — your "
                f"{runs.PSMUX_DATA_DIR}={ambient} {owner} "
                f"(`bmad-loop mux` prints the export that reaches these)",
                file=sys.stderr,
            )
        return
    # The degrade arms, and the ones an operator most needs told: no root could
    # be derived, so every psmux verb this command runs — the kill path included
    # — addresses a registry that is not bmad-loop's own. With an ambient value
    # that is THEIR registry as found; with none it is psmux's shared default.
    # Cleanup will not claim an untagged session in either
    # (`runs._registry_proves_ownership`), but silence would still read as
    # "bmad-loop is using its own registry".
    if ambient is not None:
        print(
            f"warning: no state root could be derived, so bmad-loop has no registry of "
            f"its own here and is using {runs.PSMUX_DATA_DIR}={ambient} as found — set "
            f"{envvars.STATE_DIR} to an absolute path, or unset it, to get one",
            file=sys.stderr,
        )
        return
    # No ambient value either: psmux's shared default is what every verb here
    # will address. Unconditional now — the namespacing gate above already
    # returned on a transport with no registry for the degrade to have cost.
    print(
        f"warning: no state root could be derived, so bmad-loop has no registry of "
        f"its own here and is using the multiplexer's shared default registry — set "
        f"{envvars.STATE_DIR} to an absolute path, or unset it, to get one",
        file=sys.stderr,
    )


def _reject_bad_run_id(run_id: str | None) -> int | None:
    """Guard the hidden ``--run-id`` flag before the id becomes a directory name, a
    multiplexer session name and a git ref component. Rejects rather than sanitizes
    (see ``runs.is_valid_run_id``): a coerced id would no longer name the run the
    caller asked for. Returns 1 to abort, None to proceed."""
    if run_id is not None and not runs.is_valid_run_id(run_id):
        print(
            f"error: invalid --run-id {run_id!r} — expected {runs.RUN_ID_RE.pattern} "
            f"(at most {MAX_SEGMENT} characters, not a reserved device name, and not "
            f"the reserved control-session shape 'ctl'/'ctl-…' in any letter case)",
            file=sys.stderr,
        )
        return 1
    return None


def _reject_isolation_conflict(paths: bmadconfig.ProjectPaths, pol) -> int | None:
    """Refuse `isolation = "worktree"` when the project is not inside `repo_root` — a
    DISJOINT layout (#414, narrowed to that layout by DW-379; a project nested in
    `repo_root` is supported). Returns 1 to abort, None to proceed — the
    `_reject_bad_run_id` shape.

    Called from the four sites that return an rc to a human: `cmd_run`, `cmd_sweep`,
    `_resume_paused_run` — the shared helper behind both `resume` and `resolve`'s
    re-arm — and `cmd_resolve`, which calls it TWICE: once before the interactive
    session and once after the config re-read that authorises the re-arm. A fifth
    site, the auto-triggered child sweep in `_sweep_factory`, shares the refusal but
    not this disposition: it has no rc channel, so it raises (see the comment there).

    Keyed on provisioning-or-arming a run against the config, NOT on Engine
    construction: `cmd_resolve` constructs no Engine and delegates to
    `_resume_paused_run` for that, but `runs.rearm_escalation` mutates persisted run
    state — advancing the attempt baseline and re-stamping the spec — against the
    same `repo_root` this refuses, and it does so BEFORE the delegate is reached. A
    refusal keyed on Engine construction alone therefore arrives after the damage.
    Both keyings exclude the same wider "loads policy.toml" set, which does not all
    provision — `_configure_mux` reads the file on every command and builds nothing;
    `cmd_validate` and `cmd_clean` load it and never mount a worktree.

    `validate` deliberately does not call this — it reports rather than aborts, so
    it renders the same message as a Finding and keeps running its other gates."""
    conflict = bmadconfig.worktree_isolation_conflict(paths, pol.unit_isolation)
    if conflict is None:
        return None
    print(conflict, file=sys.stderr)
    return 1


def _reject_parallel_source(pol, state: RunState) -> int | None:
    """Refuse to resume or re-arm a run that ``[scm]`` parallel fan-out cannot
    drive (:func:`runsetup.parallel_source_conflict`, the one predicate the TUI
    re-arm shares). Returns 1 to abort, None to proceed — the
    ``_reject_isolation_conflict`` shape, taken right after it in
    ``_prepare_resume_locked`` and ``_resolve_config_refusal``, and in
    ``_resolve_pre_session_gates`` ahead of every resolve path's first write.
    Exit 1, not USAGE: a resume is not a malformed invocation."""
    conflict = runsetup.parallel_source_conflict(state, pol.scm)
    if conflict is None:
        return None
    print(conflict, file=sys.stderr)
    return 1


def _sweep_store_source(paths: bmadconfig.ProjectPaths, pol: policy_mod.Policy) -> str:
    """:func:`ticketstore.sweep_store_source` under the policy's ``[stories]
    source``."""
    return ticketstore.sweep_store_source(paths, pol.stories.source)


def _reject_store_topology(
    project: Path,
    pol,
    source: str,
    *,
    recorded: dict[str, str | None] | None = None,
    initiative: str | None = None,
) -> int | None:
    """Refuse a tickets run whose ticket store tickets runs cannot drive
    (:func:`ticketstore.store_conflict`: a refused layout, or — given the run's
    ``recorded`` ``RunState.store_topology`` — a store that changed since the run
    started). Returns 1 to abort, None to proceed — the
    :func:`_reject_isolation_conflict` sibling, called beside it from every
    run-arming surface that returns an rc to a human; the surfaces without an rc
    channel call the predicate itself. Outside tickets mode it is a no-op.
    ``initiative`` names a chained run's child initiative, whose store is judged
    on its own (:func:`ticketstore.store_conflict`); unset, the predicate is
    called exactly as before chains existed."""
    chained = {} if initiative is None else {"initiative": initiative}
    conflict = ticketstore.store_conflict(
        project, source, pol.unit_isolation, recorded=recorded, **chained
    )
    if conflict is None:
        return None
    print(f"error: {conflict}", file=sys.stderr)
    return 1


def _store_initiative(state: RunState) -> str | None:
    """The ``initiative`` a recorded run's store is judged on
    (:func:`_reject_store_topology`): a chained run's child (``state.initiative``
    when ``state.parent_initiative`` is set — a child folder can have its own
    topology), else None, so an unchained run is judged as before chains existed."""
    return state.initiative if state.parent_initiative is not None else None


def _store_extra_args_roles(pol, source: str) -> tuple[str, ...]:
    """The roles a ``source`` run launches whose resolved adapter sets
    ``extra_args`` — for the ``tickets.store-sandbox`` warning."""
    roles = worksource.launch_roles(source, pol.gates.retrospective)
    return tuple(role for role in roles if pol.adapter.resolved(role).extra_args)


def _store_sandboxed_roles(pol, source: str) -> tuple[str, ...]:
    """The roles a ``source`` run launches under a non-bypass
    ``adapter.permission_mode`` — for the ``tickets.store-sandbox`` warning."""
    roles = worksource.launch_roles(source, pol.gates.retrospective)
    return tuple(role for role in roles if pol.adapter.resolved(role).permission_mode != "bypass")


def _reject_under_floor_git(project: Path) -> int | None:
    """Refuse to start against a git older than `verify.GIT_FLOOR`. Returns
    `ExitCode.FAILURE` to abort, None to proceed — the `_reject_bad_run_id` shape.

    Called from the four Engine-construction sites, with the same split of
    dispositions as `_reject_isolation_conflict`: an rc to a
    human from `cmd_run`, `cmd_sweep` and `_resume_paused_run`, and a raise from the
    auto-triggered child sweep in `_sweep_factory`, which has no rc channel.

    Takes the PROJECT root, not `paths.repo_root`. `git version` answers for the
    git BINARY and reads no repository, so the directory only has to exist — and
    `repo_root` is an operator-set config key that need not, while `project` is what
    `_project()` already resolved. Probing the configurable one would spend this
    refusal on a mistyped `repo_root`, reporting a broken git to someone whose git
    is fine and burying the isolation refusal that names the real fault. `validate`
    and `diagnose` probe the project root for the same reason.

    FAIL CLOSED on both arms. An unparseable `git version` is refused by
    `verify.git_below_floor`, and a git that could not be run at all — absent,
    unspawnable, timed out — is refused here: a run that cannot ask git its version
    is not a run that should reach `git worktree add`. Neither degrades to "assume
    it's fine", which is the only failure mode that matters for a floor.

    Unlike `_reject_isolation_conflict`, `validate` DOES report this one, as a
    `git.version` problem, so its exit code agrees with this abort."""
    try:
        found = verify.git_below_floor(project)
    except verify.GitError as e:
        print(f"error: git is required but could not be run: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    if found is None:
        return None
    print(f"error: {verify.under_floor_git_message(found)}", file=sys.stderr)
    return ExitCode.FAILURE


def _launch_profiles(pol, project: Path) -> dict[str, CLIProfile]:
    """Resolve a run's profiles ONCE, for the two human-initiated entrypoints that
    stamp an integrity baseline (`cmd_run`, `_resume_paused_run`).

    The stamp and the adapters must describe the SAME bytes. Each used to read
    `profiles/*.toml` on its own — the digest via `config_digest`, the adapters via
    `make_adapters` — so a write landing between them stamped a baseline for config
    the run never launched.

    This is NOT the child gate's check-then-use, and must not be read as one: there
    is no comparison here. At launch the on-disk config IS the trust anchor, so an
    adversary who can write in that gap could equally have written BEFORE it and
    been blessed outright, with no timing at all — the race grants no capability.
    The defect runs the other way, toward over-refusal. This pin is the one
    baseline a session cannot reach (`_sweep_factory` holds every later auto-sweep
    to it from MEMORY, unlike resume's disk-backed advisory), so a pin describing
    bytes the run did not launch makes those children refuse the config the parent
    has been running all along — every trigger, for the life of the run. The
    refusal no longer *burns* each trigger (#501: `sweeps_triggered` records only
    a child that started), but that buys nothing here: a wrong pin refuses the next
    trigger exactly as it refused the last.

    `cmd_sweep` deliberately keeps its fresh read: a human started it, and the pin
    it stamps gates no child.

    Same `ProfileError` -> `SystemExit` contract as `_trusted_config_digest`, for
    the same reason — resolving here happens a few frames EARLIER than
    `make_adapters` used to, and a misconfigured `[adapter] name` must still exit 1
    as `error: unknown CLI profile ...` rather than escape as a traceback."""
    from .adapters.profile import ProfileError

    try:
        return runsetup.resolve_profiles(pol, project)
    except ProfileError as e:
        raise SystemExit(f"error: {e}") from e


def _launch_plugin_grants(project: Path) -> GrantSet:
    """Read the project's plugin grants ONCE, for a human-present launch (`cmd_run`,
    `cmd_sweep`, resume) — #496/#497.

    The returned set is frozen and threaded down: to the preflight, to `compose_*`
    and the engine's registry build, and into the `_sweep_factory` closure, so the
    auto-sweep child is judged against the grants this launch read and never
    re-reads the store (a session could write it between launch and trigger as
    easily as it writes the plugin dir). Nothing below a launch site reads the
    store. A parallel worker launch reads it too, but unattended, so it runs only
    when the set it read matches the one its coordinator stamped
    (`_worker_grants_refusal`).

    Observation, so it never raises: an unreadable or malformed store is warned
    about and treated as no grants — which refuses every project plugin that
    needs one (fail closed), never one that runs unverified."""
    from .plugins import store

    grants = store.load_grants(project)
    if grants.fault is not None:
        print(
            f"warning: plugin grants could not be read ({grants.fault}); treating as none",
            file=sys.stderr,
        )
    return grants


def _fatal_trust_messages(verdicts, grants: GrantSet) -> list[str]:
    """Every fatal plugin-trust refusal in a `registry.preflight` result: each fatal
    per-manifest verdict, then each grant no discovered plugin claims
    (`grants.unclaimed`). Shared by the launch preflight and the dry-run banner so
    the preview refuses on exactly what the real launch does."""
    from .plugins.grants import fatal_message, missing_message, unclaimed

    fatal = [fatal_message(m.name, v) for m, v, _rel in verdicts if v.fatal]
    fatal += [
        missing_message(r.name, r.path) for r in unclaimed(grants, (v for _m, v, _rel in verdicts))
    ]
    return fatal


def _reject_plugin_trust(paths: bmadconfig.ProjectPaths, pol, grants: GrantSet) -> int | None:
    """Refuse a launch whose plugins the registry gate would refuse fatally, before
    the launch's first side effect (#496/#497).

    Judges every discovered plugin exactly as `PluginRegistry.build` will
    (`registry.preflight`: manifests and hashing only, no plugin code runs). A fatal
    verdict — a granted plugin that changed or vanished, a name in `[plugins]
    enabled` with no grant, a granted dir that cannot be read — prints its fix and returns
    FAILURE. A never-granted, un-enabled plugin is inert, not an error: it gets a
    `note:` and the launch goes on without it. Never prompts.

    This is a preflight, not the gate: the engine's build re-judges and raises on
    its own, so a path that skips this (or a plugin that changes after it) is still
    refused."""
    from .plugins import PluginError
    from .plugins.grants import TrustState
    from .plugins.registry import preflight

    try:
        # materialize: a granted plugin's snapshot write fails HERE, not from the
        # engine's registry build after a resume has re-armed its run.
        verdicts = preflight(paths.plugin_root, pol, grants, materialize=True)
    except PluginError as e:
        print(f"error: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    fatal = _fatal_trust_messages(verdicts, grants)
    for message in fatal:
        print(f"error: {message}", file=sys.stderr)
    if fatal:
        return ExitCode.FAILURE
    for m, v, rel in verdicts:
        if v.state is TrustState.REFUSED:
            print(
                f'note: plugin "{m.name}" ({rel}) is not granted and will not run; '
                f"review it, then run `bmad-loop plugins enable {m.name}` to grant it",
                file=sys.stderr,
            )
    return None


def _trusted_config_digest(pol, project: Path, *, profiles=None) -> str:
    """The launch-time integrity baseline the auto-sweep child is held to (#461
    point 4). Thin wrapper over :func:`runsetup.config_digest` for the two
    human-initiated entrypoints that stamp one (`cmd_run`, `_resume_paused_run`)
    plus `_start_sweep`.

    Its only job is the error contract: `config_digest` resolves profiles, so an
    unknown `[adapter] name` now fails a few frames EARLIER than it used to.
    `make_adapters` renders that as `error: unknown CLI profile ...` and exits 1,
    so re-raise it in the same shape rather than letting a `ProfileError`
    traceback escape a misconfigured `run`. The child-sweep gate deliberately does
    NOT go through here — there a raise is the point.

    `profiles` forwards an already-resolved `runsetup.resolve_profiles` mapping,
    so the stamped pin is taken from the same resolution the caller gated on and
    the adapters are built from — never a fresh read."""
    from .adapters.profile import ProfileError

    try:
        return runsetup.config_digest(pol, project, profiles=profiles)
    except ProfileError as e:
        raise SystemExit(f"error: {e}") from e


def _reconcile_stale(project: Path, paths: bmadconfig.ProjectPaths, pol) -> None:
    """Tear down worktrees leaked by a prior run that stopped mid-flight, before
    starting a new run/sweep — the clean-finish GC never reached them. Gated on
    [cleanup] auto_clean_on_finish; only touches terminal (finished/stopped) dead
    runs, never anything resumable."""
    if not pol.cleanup.auto_clean_on_finish:
        return
    freed, fault = runs.reconcile_stale_worktrees(paths.repo_root, project)
    if freed:
        print(f"reclaimed {len(freed)} stale worktree(s) from prior runs")
    if fault is not None:
        # DW-468/DW-470: an unread run, or a worktree list git would not give, was
        # not reconciled; "reclaimed nothing" must not stand for it. Advisory — the
        # new run does not depend on this sweep.
        print(f"warning: stale-worktree reconcile incomplete: {fault}", file=sys.stderr)


# ----------------------------------------------------------------- commands


def _validate_environment_probes(
    pol: policy_mod.Policy, cwd: Path, report: ValidationReport, *, run: bool
) -> None:
    """The ``[environment] probes`` findings of ``validate`` (DW-526).

    Opt-in, like ``--render-probe``: a probe is operator-authored shell, and plain
    validate must stay non-executing for a fresh clone. Without ``run`` a
    configured list is only noted — an ``ok`` severity on purpose (a warning on
    every plain validate would teach operators to ignore warnings), and the
    message plus ``detail.run: false`` say plainly that nothing ran. With no
    probes and no flag, nothing is reported, so that output is unchanged.

    With ``run`` every probe runs (:func:`verify.check_environment_probes`, not
    fail-fast) and each is one ``environment.probe`` finding. ``returncode`` is
    None when no exit status exists — a timeout, a spawn fault, an interrupt —
    because the runner's sentinels are not exit codes and the ``--json`` contract
    must not publish them as one."""
    probes = pol.environment.probes
    timeout_s = pol.environment.probe_timeout_s
    if not run:
        if probes:
            report.ok(
                "environment.probes-not-run",
                f"{len(probes)} [environment] probe(s) configured, not run "
                "— pass --probes to execute them",
                {"probes": list(probes), "run": False},
            )
        return
    if not probes:
        report.ok(
            "environment.probes-none",
            "no [environment] probes configured — nothing to run",
        )
        return
    for index, check in enumerate(verify.check_environment_probes(pol, cwd)):
        result = check.result
        exited = check.status not in ("timeout", "interrupted") and result.spawn_error is None
        detail = {
            "command": result.command,
            "index": index,
            "status": check.status,
            "returncode": result.returncode if exited else None,
            "reason": check.reason,
            "timeout_s": timeout_s,
            "cwd": str(cwd),
        }
        if check.status == "pass":
            report.ok("environment.probe", f"environment probe passed: {result.command}", detail)
            continue
        if check.status == "fail":
            message = f"environment probe failed ({check.reason}): {result.command}"
        else:  # timeout / interrupted: the reason already reads as the verdict
            message = f"environment probe {check.reason}: {result.command}"
        tail = next(
            (line.strip() for line in reversed(result.output_tail.splitlines()) if line.strip()),
            "",
        )
        if tail and tail not in check.reason:
            message += f" — {tail}"
        report.fail("environment.probe", message, detail)


def _check_opencode_version(
    report: ValidationReport, profile_name: str, resolved: str
) -> tuple[int, int, int] | None:
    """``adapter.opencode-version``: which OpenCode server API ``resolved`` would
    run, judged by the same :func:`opencode_protocol.support_verdict` the adapter
    refuses unsupported majors with. OK or a warning, never a problem. Returns the
    parsed version (None when unreadable), which ``skills.user-root-unsupported``
    reads.

    Called only once ``binary_runs`` saw ``--version`` exit 0, so a read that
    now fails, times out, or prints nothing is not ``adapter.binary-unrunnable``'s
    finding: it is a warning here, because the run reads the same output and
    refuses to start on it."""
    from . import probe as probe_mod
    from .adapters.opencode_protocol import (
        parse_opencode_version,
        support_verdict,
        supported_ranges,
    )

    first_line = probe_mod.binary_version_text(resolved)
    if first_line is None:
        report.warn(
            "adapter.opencode-version",
            f"{profile_name}: `--version` exited 0 once, but a second read failed, "
            f"timed out, or printed nothing — runs read it to pick the server API "
            f"and refuse to start without one (supported: {supported_ranges()})",
            {"profile": profile_name, "path": resolved, "output": None},
        )
        return None
    detail: dict[str, object] = {"profile": profile_name, "path": resolved, "output": first_line}
    version = parse_opencode_version(first_line)
    if version is None:
        report.warn(
            "adapter.opencode-version",
            f"{profile_name}: `--version` printed {first_line[:200]!r}, which names no "
            f"OpenCode version — runs will refuse to start (supported: {supported_ranges()})",
            detail,
        )
        return None
    verdict, message = support_verdict(version)
    detail["version"] = ".".join(str(part) for part in version)
    detail["verdict"] = verdict
    if verdict == "ok":
        report.ok("adapter.opencode-version", f"{profile_name}: {message}", detail)
    elif verdict == "unsupported-major":
        report.warn(
            "adapter.opencode-version",
            f"{profile_name}: {message} — runs will refuse to start",
            detail,
        )
    else:
        report.warn(
            "adapter.opencode-version",
            f"{profile_name}: {message} — it may work; upgrade if sessions misbehave",
            detail,
        )
    return version


def _check_codex_version(report: ValidationReport, profile: CLIProfile, resolved: str) -> None:
    """``adapter.codex-version``: whether ``resolved`` accepts ``--no-daemon``
    (Codex >= :data:`codex_trust.CODEX_MIN_VERSION`) and whether ``profile``
    passes it. Without it a session can attach to a shared app-server daemon that
    runs tools and hooks with the daemon's env, so they never see BMAD_LOOP_*.
    OK or a warning, never a problem: validate's rc is a compatibility contract.

    Called only once ``binary_runs`` saw ``--version`` exit 0, like
    :func:`_check_opencode_version`, so an unreadable second read warns here."""
    from . import probe as probe_mod
    from .codex_trust import CODEX_MIN_VERSION, NO_DAEMON_ARG, parse_codex_version

    floor = ".".join(str(part) for part in CODEX_MIN_VERSION)
    first_line = probe_mod.binary_version_text(resolved)
    if first_line is None:
        report.warn(
            "adapter.codex-version",
            f"{profile.name}: `--version` exited 0 once, but a second read failed, "
            f"timed out, or printed nothing — sessions need Codex >= {floor} for "
            f"{NO_DAEMON_ARG}",
            {"profile": profile.name, "path": resolved, "output": None},
        )
        return
    detail: dict[str, object] = {"profile": profile.name, "path": resolved, "output": first_line}
    version = parse_codex_version(first_line)
    if version is None:
        report.warn(
            "adapter.codex-version",
            f"{profile.name}: `--version` printed {first_line[:200]!r}, which names no "
            f"Codex version — sessions need Codex >= {floor} for {NO_DAEMON_ARG}",
            detail,
        )
        return
    found = ".".join(str(part) for part in version)
    detail["version"] = found
    if version < CODEX_MIN_VERSION:
        detail["verdict"] = "below-floor"
        report.warn(
            "adapter.codex-version",
            f"{profile.name}: codex {found} is older than {floor}: it rejects "
            f"{NO_DAEMON_ARG} and every session exits at launch; upgrade Codex",
            detail,
        )
    elif NO_DAEMON_ARG not in profile.launch_args:
        detail["verdict"] = "no-daemon-missing"
        report.warn(
            "adapter.codex-version",
            f"{profile.name}: launch_args lack {NO_DAEMON_ARG}, so sessions can attach "
            "to a shared Codex app-server daemon whose tools and hooks never see the "
            "BMAD_LOOP_* environment",
            detail,
        )
    else:
        detail["verdict"] = "ok"
        report.ok(
            "adapter.codex-version",
            f"{profile.name}: codex {found} runs sessions with {NO_DAEMON_ARG}",
            detail,
        )


def _check_hook_events_complete(
    report: ValidationReport, profile: CLIProfile, parsed: dict, hook_config: Path
) -> None:
    """``hooks.events-incomplete``: once the Stop relay is registered, whether
    every other native event the profile maps runs its relay too. A config written
    before the profile mapped an event (claude's ``StopFailure``) still completes
    sessions but never delivers that event. OK or a warning, never a problem:
    validate's rc is a compatibility contract.

    A missing event the version gate would leave out again names its floor and
    the version found, not a bare "re-run init" that would change nothing. The
    gate probes ``<binary> --version`` only when something is missing, the
    profile has floors, and the profile is packaged: `binary` and `env` of an
    overlay or entry-point profile are project-controlled, and validate never
    executes them (#294). Such a profile's floored events are named with their
    floor and no version."""
    detail: dict[str, object] = {"profile": profile.name, "config_path": str(hook_config)}
    missing = install.missing_relay_events(parsed, profile.hooks.dialect, profile.hooks.events)
    if not missing:
        report.ok(
            "hooks.events-incomplete",
            f"every {profile.name} hook event runs the bmad-loop relay",
            detail,
        )
        return
    if profile.packaged:
        registrable, gate_notes = install.gated_hook_events(profile)
    else:
        floors = profile.hooks.event_min_versions
        registrable = {n: c for n, c in profile.hooks.events.items() if n not in floors}
        gate_notes = [
            f"{native} hook needs {profile.binary} >= {floor} ({profile.name}; version "
            f"not probed for a project-owned profile) — on such a version, re-run "
            f"`bmad-loop init --cli {profile.name}`"
            for native, floor in floors.items()
        ]
    rerun = [native for native in missing if native in registrable]
    gated = [native for native in missing if native not in registrable]
    detail["missing"] = missing
    detail["gated"] = gated
    parts: list[str] = []
    if rerun:
        parts.append(
            f"{', '.join(rerun)} not registered for {profile.name} — re-run "
            f"`bmad-loop init --cli {profile.name}`"
        )
    parts.extend(note for note in gate_notes if note.split(" ", 1)[0] in gated)
    report.warn("hooks.events-incomplete", "; ".join(parts), detail)


def _workspace_line(pol: policy_mod.Policy, paths: bmadconfig.ProjectPaths) -> str:
    repos = ", ".join(f"{name}={path}" for name, path in pol.workspace.repos)
    line = f"workspace: BMAD {paths.project}, code {repos} (isolation: {pol.scm.isolation})"
    context = multirepo.application_context(pol.workspace)
    return f"{line}. {context}" if context else line


def _validate_workspace(
    report: ValidationReport,
    pol: policy_mod.Policy,
    paths: bmadconfig.ProjectPaths,
    source: str,
    spec_folder: str,
) -> None:
    """validate's workspace rows: the resolved layout, each code repository with no
    command of its own or shared, and the items no run could route yet."""
    workspace = pol.workspace
    report.ok("workspace.layout", _workspace_line(pol, paths))
    for name, _ in workspace.repos:
        if not pol.verify.commands and not dict(workspace.verify).get(name):
            report.warn(
                "workspace.verify", f"{name}: no verification commands; built-in checks only"
            )
    try:
        unmapped = multirepo.unmapped_items(paths, workspace, source, spec_folder)
    except (verify.GitError, sprintstatus.SprintStatusError, OSError, ValueError) as e:
        # The queue checks below judge the same file; this row only loses its answer.
        report.warn("workspace.targets", f"cannot read the repo assignments: {e}")
        return
    if unmapped:
        report.warn(
            "workspace.targets",
            f"{len(unmapped)} item(s) without valid repos, a run pauses on each: "
            + "; ".join(unmapped[:5])
            + ("; ..." if len(unmapped) > 5 else "")
            + ". `/bmad-loop-map-repos` proposes them",
            {"items": unmapped},
        )


def _report_bmad_config(report: ValidationReport, paths: bmadconfig.ProjectPaths) -> None:
    """The `bmad-config` ok line, plus the v7 warnings. A v6 config reports exactly
    as it always has; a v7 one names the era and the active initiative, warns when
    none is active (the artifact dirs fell back to `output_folder`), and names each
    leftover v6 key a mixed install resolved past."""
    if paths.era != "v7":
        report.ok(
            "bmad-config",
            f"BMAD config OK: artifacts at {paths.implementation_artifacts}",
            {"implementation_artifacts": str(paths.implementation_artifacts)},
        )
        return
    initiative = paths.active_initiative
    report.ok(
        "bmad-config",
        f"BMAD v7 config OK: initiative {initiative or '(none)'}, "
        f"artifacts at {paths.implementation_artifacts}",
        {
            "implementation_artifacts": str(paths.implementation_artifacts),
            "era": paths.era,
            "initiative": initiative,
        },
    )
    if not initiative:
        report.warn(
            "bmad-config.initiative-unset",
            "BMAD v7: no `[core] active_initiative` is set, so artifacts resolve to "
            f"the output folder {paths.output_folder} — set one in "
            "_bmad/custom/config.user.toml (or ask the `bmad` skill to switch it)",
            {"output_folder": str(paths.output_folder)},
        )
    if paths.ignored_v6_keys:
        report.warn(
            "bmad-config.v6-keys-ignored",
            "BMAD v7 resolved past leftover v6 keys: "
            f"{'; '.join(paths.ignored_v6_keys)} — remove them (accept `bmad setup`'s "
            "v6 cleanup) so every mode reads the same artifact home",
            {"keys": list(paths.ignored_v6_keys)},
        )


def _relay_registration_problem(project: Path, profile: CLIProfile) -> str | None:
    """Why a hooked ``profile``'s relay looks unregistered in the project hook
    config, or None when it is registered. A hookless profile has no hook config;
    the caller skips it, as validate does.

    Unlike validate, an unreadable config is a problem to report, not a crash: the
    launch warning that calls this must never abort a launch."""
    try:
        registration = install.read_relay_registration(project, profile)
    except (OSError, ValueError) as error:
        return f"{project / profile.hooks.config_path} could not be read ({type(error).__name__})"
    if registration.registered:
        return None
    if registration.fault is not None:
        return registration.fault
    if not registration.config_path.is_file():
        return f"{registration.config_path} does not exist"
    return f"{registration.config_path} does not register the bmad-loop relay"


def _codex_isolation_trust_message(
    project: Path, worktree_hook_root: Callable[[Path], Path | None]
) -> str | None:
    """validate's `hooks.trust` failure under worktree isolation, or None to query.

    Codex (>= 0.131) reads a linked worktree's hooks and hook trust from the main
    checkout when the common dir is named `.git`, so a query at the project lands
    on the same file and trust key every unit worktree uses. Other layouts keep
    per-worktree trust, which no query at the project can vouch for."""
    try:
        shared_root = worktree_hook_root(project)
    except (verify.GitError, OSError, RuntimeError) as e:
        # RuntimeError: Path.resolve() on a symlink loop (3.11/3.12)
        return f"hook trust unverifiable: could not read the git layout: {e}"
    if shared_root is not None:
        return None
    return (
        "hook trust unverifiable for future worktree sessions: this repository's "
        "worktrees do not inherit the main checkout's Codex hooks (bare, "
        "--separate-git-dir or submodule git dir), so each needs its own Codex trust "
        "grant (a run escalates an untrusted worktree before launching Codex there)"
    )


def cmd_validate(args: argparse.Namespace) -> int:

    project = _project(args)
    report = ValidationReport()

    # Policy is READ first — its [stories].source (or a --spec override) selects
    # which story-queue gate runs below (the sprint-status file, the stories.yaml
    # manifest, or the v7 ticket tree), and tickets mode resolves a mixed install
    # as BMAD v7 — but REPORTED after the BMAD config, as it always was. Loaded
    # before the queue gate so a stories-only project is not failed on a missing
    # sprint-status.yaml.
    loaded_pol = None
    policy_error: policy_mod.PolicyError | None = None
    with warnings.catch_warnings(record=True) as policy_warnings:
        # the once-per-location default would drop a repeat
        warnings.simplefilter("always", policy_mod.PolicyDeprecationWarning)
        try:
            loaded_pol = policy_mod.load(_policy_path(project))
        except policy_mod.PolicyError as e:
            policy_error = e
    deprecations: list[str] = []
    for w in policy_warnings:
        if issubclass(w.category, policy_mod.PolicyDeprecationWarning):
            deprecations.append(str(w.message))
        else:
            warnings.showwarning(w.message, w.category, w.filename, w.lineno, w.file, w.line)
    source, spec_folder = _resolve_source(args, loaded_pol)
    config_root = project

    try:
        paths = bmadconfig.load_paths(project, want_tickets=source == worksource.SOURCE_TICKETS)
        if loaded_pol is not None and loaded_pol.workspace.enabled:
            # The documents repository is the BMAD project every check below reads;
            # what sits beside the policy is read from `config_root`.
            project = paths.project
            _validate_workspace(report, loaded_pol, paths, source, spec_folder)
        _report_bmad_config(report, paths)
    except bmadconfig.BmadConfigError as e:
        report.fail("bmad-config", str(e))
        paths = None

    from .adapters import registry as adapter_registry
    from .adapters.profile import ProfileError, external_profile_errors, get_profile

    profiles = []
    profile_by_name: dict[str, CLIProfile] = {}
    pol = None
    if policy_error is not None:
        report.fail("policy", str(policy_error))
        for message in deprecations:
            report.warn("policy.deprecated", message)
    elif loaded_pol is not None:
        pol = loaded_pol
        role_names = {role: pol.adapter.resolved(role).name for role in ROLES}
        report.ok(
            "policy",
            f"policy OK: gates={pol.gates.mode}, "
            f"adapter dev={role_names['dev']}, review={role_names['review']}, "
            f"triage={role_names['triage']}, retro={role_names['retro']}",
            {"gates_mode": pol.gates.mode, "adapters": dict(role_names)},
        )
        for message in deprecations:
            report.warn("policy.deprecated", message)
        for name in dict.fromkeys(role_names.values()):
            try:
                profile = get_profile(name, config_root)
                profiles.append(profile)
                profile_by_name[name] = profile
            except ProfileError as e:
                report.fail("adapter.profile", str(e), {"profile": name})

    # #414: the one configuration where every gate below reports on a surface the
    # isolated run will never see — worktree isolation beside a `repo_root` the
    # project does not lie inside (a disjoint layout; a nested one is supported since
    # DW-379). Reported only when it fires — there is no `ok` twin, because the
    # supported case is "no such conflict", which would print a line about a coupling
    # most projects have never configured either half of. Needs both halves loaded;
    # either failing already has its own finding above.
    if paths is not None and pol is not None:
        conflict = bmadconfig.worktree_isolation_conflict(paths, pol.unit_isolation)
        if conflict is not None:
            report.fail(
                "policy.isolation-repo-root",
                conflict,
                {"repo_root": str(paths.repo_root), "project": str(paths.project)},
            )
        # DW-485: advisory, one per dir, and silent when nothing is shared — the
        # same no-`ok`-twin reasoning as the gate above.
        for key, shared in bmadconfig.shared_artifact_dirs(paths, pol.unit_isolation):
            report.warn(
                "policy.isolation-shared-artifact-dir",
                f"{key} ({shared}) is inside repo_root ({paths.repo_root}) but outside "
                f'the project ({paths.project}): under isolation = "worktree" it is '
                "shared with the main checkout, not per-worktree — every isolated "
                "session reads and writes the main checkout's copy. Move it inside the "
                "project for a per-worktree copy, or keep it if sharing is intended.",
                {
                    "key": key,
                    "path": str(shared),
                    "repo_root": str(paths.repo_root),
                    "project": str(paths.project),
                },
            )

    # The engine builds its registry from `paths.repo_root` (a `repo_root:` override
    # under isolation = "none" points it at another checkout), so read the manifests
    # that run will load. A failed BMAD config already failed above; fall back to
    # the project dir so the manifest check still reports something.
    plugin_root = paths.plugin_root if paths is not None else project
    _validate_plugin_manifests(plugin_root, report)
    _validate_plugin_trust(plugin_root, config_root, pol, report)
    _validate_bundled_plugins(
        plugin_root, paths.project if paths is not None else project, pol, report
    )

    # Built exactly the way run/sweep's real preflight builds it, so validate's
    # verdict and their abort cannot disagree. Deliberately NOT `[p.skill_tree for p
    # in profiles]`: that carries triage's tree, and every skills check below asks a
    # dev-primitive question. The `pol is not None` guard is load-bearing —
    # `resolved` never raises, so the except above fires only on a policy that failed
    # to load, and an unguarded call would crash validate instead of reporting the
    # parse failure.
    from .plugins import store as plugin_store

    dev_profiles = (
        _scoped_profiles(config_root, pol, plugin_root, plugin_store.load_grants(config_root))
        if pol is not None
        else {}
    )
    dev_trees = list(dev_profiles)

    if paths:
        _QUEUE_VALIDATORS[source](
            project,
            paths,
            spec_folder,
            dev_trees,
            report,
            bool(getattr(args, "probes", False)),
            pol,
        )

    # `git_answers` carries ONE fact from this probe to the two below it: not
    # whether the tree was clean, but whether the binary answered at all. A
    # non-zero rc IS an answer and leaves it True — the next git command will fail
    # just as promptly, and the version probe is the one that names WHY the host is
    # refused, so an rc-level fault here (dubious ownership, a corrupt index, a
    # directory that is not a repo) must not cost the operator that second finding.
    # Spawn and timeout are the opposite: git is not going to start, or is not
    # going to return, and each further probe re-pays the entire `GIT_TIMEOUT_S` to
    # learn what this one already reported. Three probes against one hung git is
    # three deadlines — on the 120s default, six minutes to print one line.
    #
    # Probes the CODE root, as `cmd_run` and `cmd_sweep` do, so validate's verdict and
    # their abort cannot disagree under a `repo_root:` override whose checkout is dirty
    # outside the project (DW-379) — with the project's own policy.toml excluded at its
    # offset there. A config that failed to load already failed above; the project is
    # probed then, as before.
    #
    # The probed root is named (text and detail) only under a `repo_root` override,
    # so the default config's output stays byte-identical.
    git_answers = True
    clean_root = paths.repo_root if paths is not None else project
    overridden = clean_root != project
    where = f" ({clean_root})" if overridden else ""
    try:
        if not verify.worktree_clean(
            clean_root, project=paths.project if paths is not None else None
        ):
            report.fail(
                "git.worktree-clean",
                f"git worktree is not clean{where} — commit or stash before running",
                {"root": str(clean_root)} if overridden else None,
            )
        else:
            report.ok("git.worktree-clean", f"git worktree clean{where}")
    except verify.GitError as e:
        git_answers = not isinstance(e, (verify.GitSpawnError, verify.GitTimeoutError))
        report.fail("git.probe", f"git check failed: {e}")

    # A `problem`, not a warning, and deliberately so: `_reject_under_floor_git`
    # aborts run/sweep/resume on exactly this condition, and validate's verdict and
    # their abort must not disagree (the reason the adapter/profile block below is
    # built the way run's real preflight builds it). Both render
    # `verify.under_floor_git_message`, so the surfaces cannot drift apart in wording
    # either.
    #
    # Silent on `GitError`: `git.probe` immediately above already owns "git did not
    # answer" — worktree_clean runs first and raises the same taxonomy from the same
    # binary, so a second line would double-report one fault. Same disposition as
    # `git.render-tracked` below. The `git_answers` skip is that same disposition
    # made cheap, not a new one: what it skips is exactly the branch that was
    # already silent, so the report reads identically either way.
    if git_answers:
        try:
            if (found := verify.git_below_floor(project)) is not None:
                report.fail(
                    "git.version", verify.under_floor_git_message(found), {"reported": found}
                )
            else:
                report.ok("git.version", f"git {verify.git_floor_text()}+ satisfied")
        except verify.GitError:
            pass

    # An ignore/exclude cannot shield renderer output that is already in the index.
    # This is advisory: tracked output causes churn but does not prevent a session
    # from running. A failed git probe stays silent rather than fabricating an OK.
    if git_answers:
        try:
            if verify.path_tracked(project, install.RENDER_DIR_REL):
                report.warn(
                    "git.render-tracked",
                    f"{install.RENDER_DIR_REL}/ is tracked by git; run "
                    f"`git rm -r --cached {install.RENDER_DIR_REL}` and commit once to stop "
                    "committing rendered skill output",
                    {"path": install.RENDER_DIR_REL},
                )
        except verify.GitError:
            pass

    # Advisory, and gated on `git_answers` for the same reason as the probe above:
    # `_validate_deferred_ledger` runs before the `git.worktree-clean` probe, so a
    # git-backed check placed there would re-pay a hung git's full deadline.
    if git_answers and paths is not None:
        _validate_deferred_ledger_tracking(paths, report)
        _validate_isolated_ledger_ignored(paths, pol, report)

    report.extend(_platform_preflight(project))

    # #231: notify.desktop defaults to true but only fires when a platform notifier
    # exists (osascript/PowerShell/notify-send). When none does, the setting is
    # silently inert — warn so it stops being a no-op nobody can see.
    if pol is not None and pol.notify.desktop and gates.desktop_notifier_kind() is None:
        # The ATTENTION file is only a fallback when notify.file is also on; with it
        # off there is no alert channel left at all, so say so rather than pointing
        # at a file that is never written.
        channel = (
            "the ATTENTION file in the run directory is the only alert channel left"
            if pol.notify.file
            else "notify.file is also off, so no alert channel is configured — enable notify.file"
        )
        report.warn(
            "notify.desktop-unavailable",
            f"notify.desktop is set but no desktop notifier is available on "
            f"{sys.platform} — desktop notifications are silently skipped; "
            f"{channel} (macOS ships osascript; Linux needs notify-send; Windows "
            f"needs PowerShell). Install one or set notify.desktop = false.",
            {"platform": sys.platform},
        )

    from . import probe as probe_mod

    packaged_binaries = {p.binary for p in profiles if p.packaged}
    # tool -> the path `which` returned, for packaged binaries whose `--version`
    # exited 0 — the only ones a later check may execute again (see below).
    runnable: dict[str, str] = {}
    for tool in dict.fromkeys(p.binary for p in profiles):
        resolved = shutil.which(tool)
        if resolved:
            report.ok("adapter.binary", f"{tool} found", {"binary": tool})
        else:
            report.fail("adapter.binary", f"{tool} not found on PATH", {"binary": tool})
            continue
        # #294: the gate above answers "a file with that name carries the execute
        # bit", which a dead WSL/npm shim satisfies while every launch of it fails.
        # So validate went green on an install that could not start a session —
        # and opencode_http's own "binary not found" remedy points the user at
        # `bmad-loop validate`, which then told them everything was fine. Probe the
        # path `which` RETURNED rather than the bare name: re-resolving is a TOCTOU,
        # and on Windows the PATHEXT shim `which` picked is the very file at issue.
        # Probe ONLY a binary a PACKAGED profile named. `binary` is
        # project-controlled end to end — policy.toml picks the profile and
        # `.bmad-loop/profiles/*.toml` supplies its fields, both arriving with a
        # clone — and this line EXECUTES it, inside the one command a user runs to
        # decide whether a checkout is safe to run at all (the TUI runs it too).
        #
        # The boundary is provenance because no test on the SPELLING of `binary`
        # can hold: rejecting a path (`./tool`) still leaves a bare `pwn`, which
        # `which` resolves to a repository file whenever a checkout-local
        # directory is on PATH. "Who wrote this profile" is the question actually
        # being asked, and it has a categorical answer. An overlay or entry-point
        # profile keeps the pre-#294 behavior: resolved, reported found, never
        # launched. #294's own case is a packaged profile (opencode), so the dead
        # WSL/npm shim is still caught.
        #
        # What this bounds is WHICH NAME is probed, never what that name resolves
        # to. Resolution is `shutil.which` against the user's PATH, so a PATH
        # carrying a checkout-local directory can still answer `claude` with a
        # file the clone ships. That residual is deliberate and is NOT a hole this
        # gate is failing to close: the name is ours rather than the project's, and
        # the same resolution is what the session launch itself performs — the
        # generic adapter puts this bare `binary` at argv[0] (adapters/generic.py)
        # and the opencode adapter calls the identical `shutil.which` before
        # spawning (adapters/opencode_http.py). A PATH that redefines `claude`
        # has already redefined it for the run, and for the user's own shell.
        # Refusing checkout-local RESOLUTIONS would be a different guard, over a
        # predicate (realpath containment) that leaks through symlinks, `..`,
        # win32 case-folding, UNC paths, and worktree-root vs project-root.
        if tool not in packaged_binaries:
            continue
        rc = probe_mod.binary_runs(resolved)
        if rc == 0:
            runnable[tool] = resolved
            continue
        # Any nonzero code, never an allowlist: #294's own transcript reports rc 2
        # and a reproduction of the same shim exits 127, the code being a property
        # of the shell and the failure mode. {126, 127} would miss the case fixed.
        #
        # `warning`, deliberately, and not to be promoted without evidence: severity
        # `problem` is validate's exit code (checks.py), and rc is a compatibility
        # contract (AGENTS.md). Nothing rules out one of claude/codex/gemini/copilot/
        # antigravity answering `--version` nonzero on a perfectly live install, and
        # that user must not start failing validate.
        outcome = "could not be launched" if rc is None else f"exited {rc}"
        report.warn(
            "adapter.binary-unrunnable",
            f"{tool} is on PATH at {resolved} but `{tool} --version` {outcome} — "
            "the usual cause is a stale or broken install (a dead WSL/npm shim), "
            "and runs using it would then fail to start; a CLI that does not "
            "implement `--version` also lands here. Reinstall it or fix PATH, or "
            "ignore this if that CLI has no `--version`.",
            {"binary": tool, "path": resolved, "returncode": rc},
        )

    registered_relays: set[tuple[Path, str]] = set()
    relay_interpreters: set[str] = set()
    # the server version each probed opencode-http profile reports, for the
    # user-root check below (`skills.user-root-unsupported`)
    opencode_versions: dict[str, tuple[int, int, int] | None] = {}
    for profile in profiles:
        # Keyed on the adapter KIND, not on `hookless`. httpx is the bundled
        # opencode family's optional extra — a fact about one adapter class, which
        # is a different question from "does this profile register hooks". Those
        # were the same question only while `hookless` selected the adapter; the
        # registry decoupled them, so a hookless profile driven by some other
        # registered kind needs nothing from `bmad-loop[opencode]` and must not be
        # FAILed with a remedy that installs the wrong package. Naming one bundled
        # kind here is not the hardcoded-valid-set the registry exists to remove:
        # the set of VALID kinds is only ever `known_adapter_kinds()` (below).
        if profile.adapter == adapter_registry.OPENCODE_HTTP:
            # Surface a missing install here instead of at run start.
            if importlib.util.find_spec("httpx") is not None:
                report.ok(
                    "adapter.httpx",
                    f"httpx available for {profile.name}",
                    {"profile": profile.name},
                )
            else:
                report.fail(
                    "adapter.httpx",
                    f"{profile.name}: httpx not installed — "
                    f"run `pip install 'bmad-loop[opencode]'`",
                    {"profile": profile.name},
                )
            # The serve argv is `[binary, *launch_args, "serve", <owned flags>]`
            # (`_serve_argv`). A shape it cannot serve would otherwise surface
            # only at run start, as SPAWN_ATTEMPTS failed health polls. A pure
            # shape check — never a probe: `binary` is project-controlled (#294).
            # `warning`: validate's exit code is a compatibility contract.
            # Imported here, not at the top of cmd_validate, so a project with no
            # opencode-kind profile never imports the opencode module (the import
            # itself is httpx-free: `_require_httpx` is lazy).
            from .adapters.opencode_http import launch_args_unservable

            unservable = launch_args_unservable(profile.binary, profile.launch_args)
            if unservable is not None:
                report.warn(
                    "adapter.launch-args-unservable",
                    f"{profile.name} (opencode-http): {unservable}",
                    {
                        "profile": profile.name,
                        "binary": profile.binary,
                        "launch_args": list(profile.launch_args),
                    },
                )
            # The server API major the run would detect from `--version` (#847):
            # 2.x replaced 1.x under the same binary name. Read only for a binary
            # already proven runnable above — that is the packaged-provenance gate
            # (#294), and a failed first `--version` is `adapter.binary-unrunnable`'s
            # finding, not this one's. Never a problem: the run itself refuses an
            # unsupported major with a clear error, and validate's rc is a
            # compatibility contract.
            resolved_binary = runnable.get(profile.binary)
            if resolved_binary is not None:
                opencode_versions[profile.name] = _check_opencode_version(
                    report, profile.name, resolved_binary
                )
        if profile.hooks.dialect == "codex-hooks-json":
            # The same packaged-provenance gate as the opencode read above; never
            # a problem, for the same rc contract.
            resolved_binary = runnable.get(profile.binary)
            if resolved_binary is not None:
                _check_codex_version(report, profile, resolved_binary)
        if profile.hookless:
            report.ok(
                "adapter.hookless",
                f"{profile.name}: hookless (HTTP/SSE transport) — no hook registration needed",
                {"profile": profile.name},
            )
            continue
        registration = install.read_relay_registration(project, profile)
        hook_config = registration.config_path
        hooks_ok = registration.registered
        parsed = registration.parsed
        if registration.fault is not None:
            report.fail(
                "hooks.config-parse",
                registration.fault,
                {"profile": profile.name, "config_path": str(hook_config)},
            )
        if isinstance(parsed, dict):
            registered_relays.update(
                install.registered_relay_paths(
                    parsed, profile.hooks.dialect, profile.hooks.events, project
                )
            )
            relay_interpreters.update(
                install.registered_relay_interpreters(
                    parsed, profile.hooks.dialect, profile.hooks.events
                )
            )
        if hooks_ok:
            report.ok(
                "hooks.registered",
                f"bmad-loop hooks registered for {profile.name}",
                {"profile": profile.name, "config_path": str(hook_config)},
            )
            assert isinstance(parsed, dict)  # `registered` is only ever True over a dict
            _check_hook_events_complete(report, profile, parsed, hook_config)
        else:
            report.fail(
                "hooks.registered",
                f"bmad-loop hooks not registered for {profile.name} in {hook_config} — "
                f"run `bmad-loop init --cli {profile.name}` to register the relay there "
                "(validate reads only the project hook config; a user- or local-scope "
                "registration is not seen)",
                {"profile": profile.name, "config_path": str(hook_config)},
            )

        if profile.hooks.dialect == "codex-hooks-json":
            from .codex_trust import (
                hook_discovery_args_safe,
                project_hook_trust,
                worktree_hook_root,
            )

            unsafe_roles = []
            if pol is not None:
                for role in ROLES:
                    cfg = pol.adapter.resolved(role)
                    if cfg.name == profile.name and not hook_discovery_args_safe(cfg.extra_args):
                        unsafe_roles.append(role)

            isolation_message = None
            if profile.packaged and not git_answers:
                # git did not start or did not return above, and the trust query
                # reads the git layout (worktree mapping) itself: another probe
                # would re-pay the whole timeout to learn the same thing
                isolation_message = (
                    "hook trust unverifiable: git did not answer (see git.probe), "
                    "so the git layout was not read"
                )
            elif profile.packaged and pol is not None and pol.unit_isolation == "worktree":
                isolation_message = _codex_isolation_trust_message(project, worktree_hook_root)

            if not profile.packaged:
                trust_message = (
                    "hook trust unverifiable: project-owned Codex profile may name an "
                    "untrusted executable; validation will not launch it"
                )
            elif isolation_message is not None:
                trust_message = isolation_message
            elif not hooks_ok:
                trust_message = "hook trust cannot pass: Codex relay hooks are not registered"
            elif unsafe_roles:
                trust_message = (
                    "hook trust unverifiable: adapter.extra_args may change Codex hook "
                    f"discovery for {', '.join(unsafe_roles)}"
                )
            else:
                # Query the profile each role launches: its permission_mode's
                # args, as runsetup.make_adapters resolves them. Roles sharing
                # a launch share one query; a role that cannot run its mode is
                # adapter.permission-mode-unsupported's finding, not this one's.
                launches: dict[tuple[object, ...], tuple[CLIProfile, list[str]]] = {}
                if pol is not None:
                    for role in ROLES:
                        cfg = pol.adapter.resolved(role)
                        if cfg.name != profile.name:
                            continue
                        resolved = _permission_profile(cfg, profile)
                        if resolved is None:
                            continue
                        key = (resolved.launch_args, resolved.bypass_args)
                        launches.setdefault(key, (resolved, []))[1].append(
                            f"{role} ({cfg.permission_mode})"
                        )
                if not launches:
                    launches[()] = (profile, [])
                trust_message = None
                for resolved, roles in launches.values():
                    trust = project_hook_trust(project, resolved)
                    if trust.status != "trusted":
                        trust_message = trust.reason
                        if len(launches) > 1:
                            trust_message += f" (launch for {', '.join(roles)})"
                        break
            if trust_message is None:
                report.ok(
                    "hooks.trust",
                    f"Codex hook trust current for {profile.name} in {project}",
                    {"profile": profile.name, "project": str(project), "binary": profile.binary},
                )
            else:
                report.fail(
                    "hooks.trust",
                    f"{profile.name}: {trust_message}",
                    {"profile": profile.name, "project": str(project), "binary": profile.binary},
                )

    # Inspect the executable each managed registration actually names. A new
    # installation in this process cannot repair an older path in a hook config.
    # Compare with the command init would write now: an old executable can remain
    # usable after switching installations, while still running an outdated relay.
    # The comparison is on the registered TEXT, the same test init's merge_hooks
    # applies: on Windows both `Path` equality and `str(Path)` normalize
    # separators, so a pre-#773 backslash registration (which Git Bash mangles,
    # stalling every session) would otherwise never be flagged.
    expected_text = None
    if registered_relays:
        hook_profile = next(profile for profile in profiles if not profile.hookless)
        try:
            expected_text = install.relay_executable_text(
                install._hook_command(project, hook_profile, "Stop")
            )
        except ProfileError:
            # No current executable to compare. The registered path still gets
            # its own presence check below; do not call it stale by inference.
            pass
    try:
        quoting_host = get_process_host()
    except ProcessHostError:
        quoting_host = None  # the platform preflight's host.process check reports it
    for relay, spelling in sorted(registered_relays):
        # DW-346: advisory, independent of presence — a metacharacter the host's
        # hook quoting leaves exposed can split or expand the command in the hook
        # shell whether or not the file exists. Warn only; `ok` is unaffected. A
        # legacy copied script is skipped: its registration names it through
        # `$CLAUDE_PROJECT_DIR`, so the substituted project path is never exposed.
        unsafe_chars = (
            quoting_host.unsafe_shell_chars(spelling)
            if quoting_host and relay.name != "bmad_loop_hook.py"
            else ()
        )
        if unsafe_chars:
            report.warn(
                "hooks.relay-path-unsafe",
                f"registered hook executable {spelling} contains shell "
                f"metacharacter(s) {' '.join(unsafe_chars)} this host's hook quoting "
                "leaves unsafe — hook runs may fail; reinstall bmad-loop under a path "
                "without them and re-run `bmad-loop init`",
                {"path": spelling, "chars": list(unsafe_chars)},
            )
        if not relay.is_file():
            report.fail(
                "hooks.relay-present",
                f"registered hook executable {relay} is missing — re-run `bmad-loop init`",
                {"path": str(relay)},
            )
        elif not os.access(
            relay, os.R_OK if relay.name == "bmad_loop_hook.py" else os.R_OK | os.X_OK
        ):
            report.fail(
                "hooks.relay-present",
                f"registered hook executable {relay} is not usable — repair its permissions or re-run `bmad-loop init`",
                {"path": str(relay)},
            )
        else:
            report.ok(
                "hooks.relay-present",
                f"registered hook executable available: {relay}",
                {"path": str(relay)},
            )
            if expected_text is not None and spelling != expected_text:
                report.warn(
                    "hooks.relay-stale",
                    f"registered hook executable {spelling} differs from this "
                    f"installation's {expected_text} — re-run `bmad-loop init` "
                    "to update the hook registration",
                    {"path": spelling, "expected_path": expected_text},
                )
    # A legacy copied-script relay runs through a PATH interpreter; one that
    # cannot be found fails every hook run as surely as a missing script. Only
    # the command's first token is looked up: after `uv run --no-project`, the
    # `python` word is resolved by uv itself, not by the hook runner's PATH.
    for interpreter in sorted(relay_interpreters):
        if shutil.which(interpreter) is None:
            report.fail(
                "hooks.relay-present",
                f"registered hook interpreter {interpreter} cannot be found — "
                "re-run `bmad-loop init` to register the installed relay",
                {"path": interpreter, "interpreter": interpreter},
            )

    # Adapter-kind validity is enforced against the LIVE registry, never a
    # hardcoded set: a profile.adapter naming no registered kind is a config error
    # (a typo, or an uninstalled plugin package). External adapter/profile packages
    # that failed to load are surfaced as warnings — selection already degraded
    # past them (the same non-blocking treatment as a failed mux backend package).
    kinds = adapter_registry.known_adapter_kinds()
    for profile in profiles:
        if profile.adapter in kinds:
            report.ok(
                "adapter.kind",
                f"{profile.name}: adapter kind {profile.adapter!r} registered",
                {"profile": profile.name, "adapter": profile.adapter},
            )
        else:
            report.fail(
                "adapter.kind",
                f"{profile.name}: unknown adapter kind {profile.adapter!r} — "
                f"known: {', '.join(kinds)} (install the plugin that provides it, "
                f"or fix the profile's `adapter`)",
                {"profile": profile.name, "adapter": profile.adapter, "known": kinds},
            )
    for ep_name, reason in sorted(adapter_registry.external_adapter_errors().items()):
        report.warn(
            "adapter.external",
            f"external adapter '{ep_name}' failed to load: {reason}",
            {"entry_point": ep_name, "error": reason},
        )
    for ep_name, reason in sorted(external_profile_errors().items()):
        report.warn(
            "adapter.external-profile",
            f"external profile '{ep_name}' failed to load: {reason}",
            {"entry_point": ep_name, "error": reason},
        )

    # opencode config-file model ids are "provider/model" (see the opencode_http docstring);
    # a bare model name silently falls back to the server's default model, so warn
    # (advisory — a note, not a FAIL: an empty model legitimately means "default").
    #
    # Keyed on the adapter KIND, for the same reason `adapter.httpx` above is: the
    # "provider/model" spelling is a fact about the opencode server's config file,
    # not about whether a profile registers hooks. Those were one question only
    # while `hookless` selected the builder; the registry decoupled them, and
    # keying on `hookless` is now wrong in BOTH directions — it warns an
    # out-of-tree hookless family whose server takes bare model names, naming a
    # convention that family does not use, and it stays silent for an
    # `opencode-http` profile carrying a hook dialect, which is exactly where the
    # bare name really does fall back to the server default.
    if pol is not None:
        for role in ROLES:
            cfg = pol.adapter.resolved(role)
            prof = profile_by_name.get(cfg.name)
            if (
                prof is not None
                and prof.adapter == adapter_registry.OPENCODE_HTTP
                and cfg.model
                and "/" not in cfg.model
            ):
                report.warn(
                    "policy.model-qualified",
                    f"{role} model {cfg.model!r} is not 'provider/model' — "
                    f"{prof.name} expects e.g. 'anthropic/claude-haiku-4-5'",
                    {"role": role, "model": cfg.model, "profile": prof.name},
                )
            # DW-483: `_serve_argv` appends extra_args AFTER the adapter-owned
            # `--port`/`--hostname`/`--print-logs`, so a repeat overrides them and
            # the health poll dials a port the server is not on. Per role, because
            # extra_args resolve per stage; the launch_args twin above is per
            # profile. Advisory, like `adapter.launch-args-unservable`: validate's
            # exit code is a compatibility contract. Lazy import: a project with no
            # opencode-kind profile never imports the opencode module.
            if (
                prof is not None
                and prof.adapter == adapter_registry.OPENCODE_HTTP
                and cfg.extra_args
            ):
                from .adapters.opencode_http import extra_args_unservable

                if (unservable := extra_args_unservable(cfg.extra_args)) is not None:
                    report.warn(
                        "policy.extra-args-unservable",
                        f"{role} adapter.extra_args for {prof.name} (opencode-http): {unservable}",
                        {"role": role, "profile": prof.name, "extra_args": list(cfg.extra_args)},
                    )
            # Reasoning effort (#643) has exactly one carrier: the opencode-http
            # kind sends it as the per-prompt `variant`. The tmux generic family
            # has no channel for it — no profile flag, no hook field — so a stage
            # that sets it there runs at the provider default with nothing to show
            # for it. Keyed on the bundled GENERIC kind, like the two checks above,
            # because "cannot carry effort" is a fact about that family; an
            # out-of-tree kind's capability is not knowable here, so it stays
            # silent rather than assert one. Advisory: severity `problem` is
            # validate's exit code, and an ignored knob does not make a run unrunnable.
            if prof is not None and prof.adapter == adapter_registry.GENERIC and cfg.effort:
                report.warn(
                    "policy.effort-unsupported",
                    f"{role} effort {cfg.effort!r} is ignored by {prof.name}: "
                    f"only the opencode-http adapter carries a reasoning-effort value",
                    {"role": role, "effort": cfg.effort, "profile": prof.name},
                )
            # DW-349: an explicit extra_args REPLACES the profile's bypass_args, so
            # an override that forgets them launches a session that stalls on a
            # permission prompt. GENERIC-only for the reason above: it is the one
            # bundled kind whose argv consumes bypass_args. Advisory, like the
            # effort check — the run is still runnable, just likely to stall.
            # Judged against the MODE-resolved profile: under a non-bypass
            # permission_mode the args extra_args replaces are that mode's. An
            # unmapped mode is not this check's finding (it fails the launch).
            if (
                prof is not None
                and (mode_prof := _permission_profile(cfg, prof)) is not None
                and (missing := _bypass_drops(cfg, mode_prof))
            ):
                report.warn(
                    "policy.bypass-dropped",
                    _bypass_dropped_message(role, mode_prof, missing, mode=cfg.permission_mode),
                    {"role": role, "profile": prof.name, "missing": list(missing)},
                )
            if prof is not None:
                _report_permission_mode(report, role, cfg, prof, pol.unit_isolation)
        # Opt-in only, like the environment probes: it launches the coding CLI.
        # Unlike `environment.probes-not-run` there is no "not run" line — the
        # default claude profile declares parked-prompt patterns, so that line
        # would print on every plain validate.
        if getattr(args, "probes", False):
            _report_launch_probes(report, pol, profile_by_name, project)

    base_findings = install.missing_base_skills(project, dev_trees)
    # gated on PROBLEMS, not on any finding: an advisory review layer (a `when`
    # gate, a phrasing this check can't confirm, a broken override) is a warning
    # that must ride alongside the ok line rather than suppress it.
    #
    # Gate on `dev_trees`, not `profiles`: policy never validates an adapter name
    # (the first test is `get_profile`), so `[adapter] name = "nosuchcli"` beside a
    # loadable `[adapter.triage]` leaves `profiles` non-empty while nothing dev-side
    # resolved — and the ok line would then be a green sentence assembled from an
    # empty probe. Can only tighten: `dev_trees` truthy implies `profiles` truthy.
    if dev_trees and not any(f.severity == "problem" for f in base_findings):
        # Name the primitive that actually resolved, not a hardcoded era: on an
        # upgraded project this is the operator's confirmation that the rename was
        # picked up (and, across trees, that both picked up the same one).
        resolved = list(
            dict.fromkeys(
                name
                for tree in dev_trees
                if (name := install.resolve_dev_primitive(project, tree)) is not None
            )
        )
        report.ok(
            "skills.base",
            f"upstream skills present ({' + '.join(resolved)} + review layers)",
            {"trees": _tree_names(dev_trees), "dev_primitive": resolved},
        )
    report.extend(base_findings)
    _report_skill_roots(report, project, pol, dev_profiles, opencode_versions, config_root)
    # The same probe `_require_base_skills` runs, against the same code root, so a
    # skill linked out of the repo under worktree isolation fails both alike.
    if dev_trees and pol is not None:
        report.extend(
            install.skill_trees_outside(
                project, clean_root, dev_trees, isolation=pol.unit_isolation
            )
        )
    report.extend(install.dev_primitive_warnings(project, dev_trees))
    # Opt-in only: the probe executes project-controlled content (the stub's argv and
    # render_skill.py), and plain validate must stay non-executing for a fresh clone.
    # Gated on `dev_trees` too, as `skills.base` is: an unloadable policy leaves it
    # empty, and "nothing to render" would be a green line from an empty probe.
    if dev_trees and getattr(args, "render_probe", False):
        report.extend(install.dev_renderer_probe(project, dev_trees))

    # The triage tree's `bmad-loop-sweep`, probed exactly as `_require_sweep_skill`
    # probes it so validate and the sweep refusal agree. Only when a triage tree
    # resolved: an unloadable triage profile is already reported above, and an ok
    # line over an empty probe would be a green sentence about nothing.
    triage_trees = _triage_trees(config_root, pol) if pol is not None else []
    if triage_trees:
        sweep_findings = install.missing_sweep_skill(project, triage_trees)
        if not sweep_findings:
            report.ok(
                "skills.sweep",
                f"{install.SWEEP_SKILL} present ({', '.join(triage_trees)})",
                {"trees": triage_trees, "skill": install.SWEEP_SKILL},
            )
        report.extend(sweep_findings)

    # DW-526. Probes run in `clean_root`, the run's code root (`repo_root`). That is
    # where a run probes too, except under worktree isolation: there each unit
    # probes its own mounted worktree, a fresh checkout validate cannot reproduce
    # (gitignored/untracked files a probe relies on are absent from it). Skipped
    # on an unloadable policy: the `policy` problem above already reports it.
    if pol is not None:
        _validate_environment_probes(
            pol, clean_root, report, run=bool(getattr(args, "probes", False))
        )

    if getattr(args, "json", False):
        # getattr, not args.json: cmd_validate is called directly by tests (and by
        # anything holding a hand-built Namespace) that predate the flag.
        machine.emit(
            validate_document(
                report,
                worksource.validate_mode(source),
                spec_folder,
                initiative=paths.active_initiative if paths is not None else "",
                era=paths.era if paths is not None else "",
                ticket_store=_reported_ticket_store(report),
            )
        )
    else:
        report.render()
    return 0 if report.passed else 1


def _reported_ticket_store(report: ValidationReport) -> dict[str, str | None] | None:
    """The topology the ``tickets.store-topology`` ok finding classified, for
    ``validate --json``'s ``ticket_store``; None when no store was classified."""
    for finding in report.findings:
        if finding.check == "tickets.store-topology" and finding.severity == "ok":
            topology = (finding.detail or {}).get("topology")
            if isinstance(topology, dict):
                return {str(k): None if v is None else str(v) for k, v in topology.items()}
    return None


def cmd_mux(args: argparse.Namespace) -> int:
    """List registered terminal-multiplexer backends and the selection, or
    persist a machine-scoped choice (`mux set <name>` / `mux set --clear`) into
    .bmad-loop/policy.toml. Never prompts — runs are unattended."""
    from .adapters.multiplexer import (
        MultiplexerError,
        detect_multiplexers,
        external_backend_errors,
        get_multiplexer,
    )

    project = _project(args)
    if args.action == "set":
        return _mux_set(project, args)
    if args.clear or args.force:
        print("error: --clear/--force apply to `bmad-loop mux set`", file=sys.stderr)
        return 1

    rows = detect_multiplexers()
    header = ("NAME", "PLATFORM", "AVAILABLE", "VERSION", "SELECTED")
    table = [
        (
            r.name,
            "yes" if r.matches_platform else "no",
            "yes" if r.available else "no",
            # detect_multiplexers folds multi-line versions (fold_version), so
            # an out-of-tree backend can't split the row and strand SELECTED.
            r.version or "-",
            f"* {_mux_reason_label(r.reason)}" if r.selected else "",
        )
        for r in rows
    ]
    widths = [max(len(h), *(len(row[i]) for row in table), 0) for i, h in enumerate(header)]
    for row in (header, *table):
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())
    # AVAILABLE answers "could this backend run here", not "could it be picked",
    # and the two diverge whenever a foreign-platform binary shares a name with
    # a local one — on Windows `tmux` is psmux's compatibility shim, so the tmux
    # row reads as a real tmux install. Explaining the row beats gating the
    # column: a forced choice genuinely does reach these backends.
    # A forced backend is exempt: it IS selected, and telling an operator the
    # row they just pinned cannot be selected reads as a contradiction of the
    # `*` marker one line above.
    stranded = [r.name for r in rows if r.available and not r.matches_platform and not r.selected]
    if stranded:
        print(
            "note: AVAILABLE means the binary answers here, not that the backend supports "
            f"{sys.platform} — {', '.join(stranded)} can only be reached by forcing the choice"
        )
    # A VERSION of `-` is the same cell whether the binary reports no version or
    # crashed answering (#428). The row can't carry the difference — a table cell
    # holds no stderr — so the dropped diagnostic is named here, beside the other
    # reason a backend looks absent for no visible cause.
    for r in rows:
        if r.version_error:
            # Whitespace-collapsed: the text carries the probe's own stderr, which
            # is routinely multi-line, and a warning that spans lines reads as
            # several unrelated ones. Not length-bounded like a table cell (#321)
            # — nothing here sizes a column, and the diagnostic IS the payload.
            detail = " ".join(r.version_error.split())
            print(f"warning: {r.name} version probe failed: {detail}", file=sys.stderr)
        # Same blindness one column over (DW-464): a PLATFORM or AVAILABLE of
        # `no` that a raising probe forced, not the host's answer.
        if r.probe_error:
            detail = " ".join(r.probe_error.split())
            print(f"warning: {r.name} backend probe failed: {detail}", file=sys.stderr)
    # A failed external package is invisible in the table (it never registered),
    # so name it here — the one place an operator looks when a backend is missing.
    for ep_name, reason in sorted(external_backend_errors().items()):
        print(f"warning: external backend '{ep_name}' failed to load: {reason}", file=sys.stderr)
    print(
        "override: BMAD_LOOP_MUX_BACKEND env var, or `bmad-loop mux set <name>` "
        f"(persists to {POLICY_FILE})"
    )
    try:
        backend = get_multiplexer()
    except MultiplexerError as e:
        # A forced unknown name (env or policy): the listing above still helps.
        print(f"FAIL: {e}", file=sys.stderr)
        return 1
    chosen = next((r for r in rows if r.selected), None)
    reason = _mux_reason_label(chosen.reason) if chosen else "fallback"
    # no selected row means _select bottomed out at its documented historical
    # fallback, which is tmux by contract — not a stale hardcoding
    name = chosen.name if chosen else "tmux"
    print(f"selection: {name} ({type(backend).__name__}) — {reason}")
    _print_registry(project)
    return 0


def _print_registry(project: Path) -> None:
    """Name the multiplexer registry this project's sessions live in, and how to
    reach them from a bare psmux.

    Without this the repo lies by omission: bmad-loop points psmux at a
    per-project root (``runs.mux_registry_root``), so an operator's own
    ``psmux ls`` — which reads psmux's default registry — shows none of this
    project's sessions and answers "no sessions" rather than erroring. Printing
    the root and a paste-ready export turns that into a fact they can act on.
    Silent on a backend with no registry namespace (tmux), which has nothing to
    disclose, and on one that cannot be selected at all — the caller has already
    reported that.

    Line per fact rather than a table row: this is a path, which is exactly the
    cell an aligned table mangles (#321), and there is only one of them."""
    from .adapters.multiplexer import MultiplexerError, get_multiplexer

    try:
        mux = get_multiplexer()
        root = mux.registry_root()
        if root is None:
            # For a namespacing backend, no root in force means the shared
            # default registry — the one situation `registry:` must not stay
            # silent about, since silence reads as "per-project as usual".
            if mux.has_registry_namespace():
                print(
                    "registry: the multiplexer's shared default (no state root "
                    f"could be derived — set {envvars.STATE_DIR} to an absolute "
                    "path, or unset it, to get a per-project one)"
                )
            return
    except MultiplexerError:
        return
    try:
        derived = str(runs.mux_registry_root(project))
    except (runs.StateRootError, OSError, RuntimeError):
        derived = None
    # A root other than the derived one is either the operator's value honoured
    # on their opt-in — asked of the same pure rule the export used — or the one
    # case the export degrades on: an underivable state root, where it leaves
    # whatever it found rather than inventing a root. Saying "derived" there
    # would be a lie about the one situation an operator most needs told.
    try:
        honor = policy_mod.load(_policy_path(project)).mux.honor_ambient_psmux_data_dir
    except (policy_mod.PolicyError, OSError):
        honor = False
    if root == derived:
        origin = "derived from the project"
    elif derived is not None and (
        runs.resolve_psmux_registry_root(derived, root, honor_ambient=honor) == root
    ):
        origin = (
            f"your own ${runs.PSMUX_DATA_DIR}, honoured by "
            "[mux] honor_ambient_psmux_data_dir — the derived root would be "
            f"{derived}"
        )
    else:
        origin = (
            f"NOT bmad-loop's — ${runs.PSMUX_DATA_DIR} as found, "
            "because no state root could be derived here"
        )
    print(f"registry: {root} ({origin})")
    # A single-quoted PowerShell literal, whose only escape is doubling the quote:
    # an unescaped `C:\Users\O'Brien\...` ends the string mid-path and the line
    # will not parse. Anything printed as paste-ready has to actually paste. Same
    # rule as `psmux_backend._pwsh_quote`, spelled out rather than imported — a
    # backend's argv quoting is not this module's to reach into, and the
    # dependency only runs the other way.
    quoted = root.replace("'", "''")
    print(
        f"  a bare `psmux ls` reads psmux's default registry, not this one — "
        f"export {runs.PSMUX_DATA_DIR} to see these sessions: "
        f"$env:{runs.PSMUX_DATA_DIR} = '{quoted}'"
    )


def _mux_set(project: Path, args: argparse.Namespace) -> int:
    from .adapters.multiplexer import detect_multiplexers

    path = _policy_path(project)
    if args.clear:
        if args.name:
            print("error: `mux set --clear` takes no backend name", file=sys.stderr)
            return 1
        policy_mod.write_mux_backend(path, None, confine_root=project)
        print(f"mux backend cleared (auto-select) in {path}")
        return 0
    if not args.name:
        print(
            "error: `mux set` requires a backend name (run `bmad-loop mux` to list), "
            "or `mux set --clear` to return to auto-select",
            file=sys.stderr,
        )
        return 1
    rows = {r.name: r for r in detect_multiplexers()}
    row = rows.get(args.name)
    if row is None and not args.force:
        known = ", ".join(sorted(rows)) or "(none registered)"
        print(
            f"error: {args.name!r} is not a registered backend; known: {known}. "
            "A plugin backend that only registers on the target machine can be "
            "persisted with --force.",
            file=sys.stderr,
        )
        return 1
    if row is not None and not row.available:
        # Deliberate choice = trusted (same doctrine as the env override), but
        # say so: a pinned backend bypasses the availability gate at launch
        # (with a warning there too — see multiplexer.mux_usable), so a
        # version-gated binary would otherwise run into its gated defect.
        print(
            f"warning: backend {args.name!r} is not available on this host (transport "
            "binary missing, version unsupported, or a required helper like `pwsh` "
            "absent); persisted anyway — launches will proceed with a warning, and "
            "`bmad-loop validate` will report it",
            file=sys.stderr,
        )
    if envvars.mux_backend():
        print(
            "note: BMAD_LOOP_MUX_BACKEND is set in this shell and outranks the persisted choice",
            file=sys.stderr,
        )
    # a junk name raises PolicyError → main()
    policy_mod.write_mux_backend(path, args.name, confine_root=project)
    print(f'mux backend set to "{args.name}" in {path}')
    return 0


def cmd_plugins(args: argparse.Namespace) -> int:
    """List discovered plugins with their trust grants, or grant/re-pin/revoke a
    project plugin (#496/#497): `plugins [list]`, `plugins enable <name>`,
    `plugins accept <name>`, `plugins revoke <name>`.

    A grant is the operator's record of the sha256 of a project plugin's whole
    directory, kept OUT of the tree (`runs.plugin_grants_path`) because the tree
    and its policy.toml are agent-writable. For a project plugin the grant
    subsumes `[plugins] enabled`, so this verb never writes policy.toml; a
    builtin's in-process module is still enabled there. Discovery reads the code
    root a run loads (`paths.repo_root`); the store is keyed by the project.
    Never prompts. `list` exits 0 whatever it finds — `validate` owns the verdict
    (`plugins.trust`)."""
    project = _project(args)
    action = args.action or "list"
    if action != "list":
        if getattr(args, "json", False):
            print(
                f"error: --json applies to `bmad-loop plugins list`, not `plugins {action}`",
                file=sys.stderr,
            )
            return ExitCode.USAGE
        if not args.name:
            print(
                f"error: `plugins {action}` requires a plugin name "
                "(run `bmad-loop plugins` to list)",
                file=sys.stderr,
            )
            return ExitCode.FAILURE
    elif args.name:
        print("error: `plugins list` takes no plugin name", file=sys.stderr)
        return ExitCode.FAILURE

    if action == "revoke":
        return _plugins_revoke(project, args.name)
    root = bmadconfig.load_paths(project).plugin_root
    if action in ("enable", "accept"):
        return _plugins_grant(project, root, args.name, accept=action == "accept")
    return _plugins_list(project, root, args)


def _plugin_roster(root: Path, pol, grants: GrantSet):
    """((manifest, verdict, row) per discovered plugin, missing rows): the verdict
    a launch would reach (`registry.preflight`) plus the digests `plugins --json`
    reports, then a ``missing`` row per grant no discovered plugin claims
    (`grants.unclaimed`; a launch refuses on each). Manifests and hashing only —
    no plugin code runs. Raises `PluginError` on a discovery fault."""
    from .documents import PluginRow
    from .plugins import PluginError
    from .plugins.digest import read_tree
    from .plugins.grants import TRUSTED_SOURCES, grant_status, needs_grant, unclaimed
    from .plugins.registry import preflight
    from .plugins.trust import enabled_names

    enabled = enabled_names(pol)
    roster = []
    verdicts = preflight(root, pol, grants)
    for m, v, rel in verdicts:
        required = needs_grant(m)
        record = grants.get(v.grant) if v.grant is not None else None
        current = None
        if required:
            try:
                current = read_tree(Path(m.scripts_dir)).digest
            except PluginError:
                current = None  # the verdict (or the status column) names the fault
        row = PluginRow(
            name=m.name,
            origin=m.source,
            # the grant key for a project plugin; the install location for a builtin
            path=Path(m.scripts_dir).as_posix() if m.source in TRUSTED_SOURCES else rel,
            hooks=bool(m.hooks),
            workflows=bool(m.workflows),
            python=m.python is not None,
            seeds=bool(m.seed_files or m.seed_globs),
            grant_required=required,
            status=grant_status(m, v),
            enabled=m.name in enabled,
            active=v.active,
            pinned_digest=record.digest if record is not None else None,
            current_digest=current,
            changed=v.changed,
        )
        roster.append((m, v, row))
    missing = [
        PluginRow(
            name=r.name,
            origin="project",
            path=r.path,
            hooks=False,
            workflows=False,
            python=False,
            seeds=False,
            grant_required=True,
            status="missing",
            enabled=r.name in enabled,
            active=False,
            pinned_digest=r.digest,
            current_digest=None,
        )
        for r in unclaimed(grants, (v for _m, v, _rel in verdicts))
    ]
    return roster, missing


def _plugins_list(project: Path, root: Path, args: argparse.Namespace) -> int:
    from .plugins import store

    pol = policy_mod.load(_policy_path(project))
    grants = store.load_grants(project)
    roster, missing = _plugin_roster(root, pol, grants)
    rows = [row for _m, _v, row in roster] + missing
    if getattr(args, "json", False):
        machine.emit(plugins_document(rows, grants.fault))
        return ExitCode.OK
    if grants.fault is not None:
        print(
            f"warning: plugin grants could not be read ({grants.fault}); "
            "every project plugin is listed as ungranted",
            file=sys.stderr,
        )
    header = ("NAME", "ORIGIN", "SURFACE", "GRANT", "ENABLED", "PATH")
    table = [
        (
            r.name,
            r.origin,
            ",".join(
                s
                for s, on in (
                    ("hooks", r.hooks),
                    ("workflows", r.workflows),
                    ("python", r.python),
                    ("seeds", r.seeds),
                )
                if on
            )
            or "-",
            r.status,
            "yes" if r.enabled else "no",
            r.path,
        )
        for r in rows
    ]
    if not table:
        print("no plugins discovered")
        return ExitCode.OK
    widths = [max(len(str(c)) for c in col) for col in zip(header, *table, strict=False)]
    for line in (header, *table):
        print("  ".join(str(c).ljust(w) for c, w in zip(line, widths, strict=True)).rstrip())
    return ExitCode.OK


def _load_grants_for_write(project: Path) -> GrantSet | None:
    """The store a grant verb rewrites, or None (after the error line) when it
    exists but cannot be read: rewriting it then would silently discard every
    grant it holds, so the operator fixes or removes it first."""
    from .plugins import store

    grants = store.load_grants(project)
    if grants.fault is not None:
        print(
            f"error: plugin grants could not be read ({grants.fault}); fix or remove "
            "the grant store, then re-run — rewriting it now would discard every grant "
            "it holds",
            file=sys.stderr,
        )
        return None
    return grants


def _save_grants_or_report(project: Path, grants: GrantSet, *, seen: GrantSet) -> bool:
    """Write ``grants`` unless the store moved off ``seen``, the store this verb
    read and decided against (a concurrent mutation would otherwise be erased)."""
    from .plugins import store

    try:
        store.save_grants(project, grants.records, expected=seen)
    except store.GrantStoreChanged as e:
        print(f"error: {e}", file=sys.stderr)
        return False
    except (OSError, runs.StateRootError) as e:
        print(
            f"error: could not write the plugin grants to {runs.plugin_grants_path(project)}: {e}",
            file=sys.stderr,
        )
        return False
    return True


def _plugins_grant(project: Path, root: Path, name: str, *, accept: bool) -> int:
    """`plugins enable <name>` (first grant) / `plugins accept <name>` (re-pin a
    changed one). Hashes the plugin dir — never imports or runs it — and records
    the digest in the out-of-tree store. Never writes policy.toml."""
    from .plugins import store
    from .plugins.digest import diff_files
    from .plugins.grants import TRUSTED_SOURCES, GrantRecord, TrustState, needs_grant
    from .plugins.registry import preflight, read_bound_tree

    grants = _load_grants_for_write(project)
    if grants is None:
        return ExitCode.FAILURE
    found = [(m, v, rel) for m, v, rel in preflight(root, None, grants) if m.name == name]
    if not found:
        print(
            f'error: no plugin named "{name}" discovered under {root} '
            "(run `bmad-loop plugins` to list)",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    [(m, verdict, rel)] = found
    if not needs_grant(m):
        if m.source in TRUSTED_SOURCES:
            why = (
                f"is a {m.source} plugin, trusted by provenance and never granted; "
                "its in-process module is enabled by naming it in [plugins] enabled "
                "(.bmad-loop/policy.toml) or toggling it in the TUI settings screen"
            )
        else:
            why = (
                "has no executable surface (no hooks, workflows, [python] or seeds), "
                "so it loads without a grant"
            )
            if verdict.grant is not None:
                why += f"; drop the grant it had with `bmad-loop plugins revoke {verdict.grant}`"
        print(f'error: plugin "{name}" {why}', file=sys.stderr)
        return ExitCode.FAILURE

    record = grants.get(verdict.grant) if verdict.grant is not None else None
    if accept and record is None:
        print(
            f'error: plugin "{name}" has no grant to accept; review it, then run '
            f"`bmad-loop plugins enable {name}`",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    if record is not None and verdict.state is TrustState.GRANTED:
        print(f'plugin "{name}" unchanged: sha256:{record.digest[:12]} is already granted')
        return ExitCode.OK
    if not accept and record is not None:
        print(
            f'error: plugin "{name}" changed since it was granted ({verdict.reason}); '
            f"review it, then run `bmad-loop plugins accept {name}`",
            file=sys.stderr,
        )
        return ExitCode.FAILURE

    tree = read_bound_tree(m)  # a PluginError is main()'s `error:` rc 1
    base = grants
    if record is not None:
        if record.name != name:
            # re-key a grant whose manifest was renamed in place
            print(f"renamed: {record.name} -> {name}")
            base = store.remove(grants, record.name)
        if record.path != rel:
            print(f"moved: {record.path} -> {rel}")
        added, removed, changed = diff_files(record.file_map(), tree.file_map())
        for label, rels in (("added", added), ("removed", removed), ("changed", changed)):
            for r in rels:
                print(f"{label}: {r}")
    granted_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    new = store.upsert(base, GrantRecord.from_tree(name, rel, tree, granted_at))
    if not _save_grants_or_report(project, new, seen=grants):
        return ExitCode.FAILURE
    print(
        f'plugin "{name}" granted: sha256:{tree.digest[:12]} ({len(tree.files)} files) '
        f"in {runs.plugin_grants_path(project)}"
    )
    return ExitCode.OK


def _plugins_revoke(project: Path, name: str) -> int:
    """`plugins revoke <name>`: drop the grant, so the plugin is inert again (or,
    still named in `[plugins] enabled`, fails the next launch). Needs no plugin
    dir — a deleted plugin's grant can still be revoked."""
    from .plugins import store

    grants = _load_grants_for_write(project)
    if grants is None:
        return ExitCode.FAILURE
    if grants.get(name) is None:
        print(f'error: plugin "{name}" has no grant to revoke', file=sys.stderr)
        return ExitCode.FAILURE
    if not _save_grants_or_report(project, store.remove(grants, name), seen=grants):
        return ExitCode.FAILURE
    print(f'plugin "{name}" grant revoked in {runs.plugin_grants_path(project)}')
    return ExitCode.OK


def _review_tree_gated(pol, root: Path, grants: GrantSet) -> bool:
    """Whether a review-role session can be spawned this run, judged statically
    (DW-380): ``[review]`` is on, or some statically-active plugin binds a
    still-enabled ``role = "review"`` workflow at any stage.

    `root` is the run's code root the plugin manifests are read from (a launch's
    ``paths.repo_root``; validate's ``plugin_root``). `grants` is the caller's
    frozen set — a launch passes the one `_launch_plugin_grants` read, so the
    skills preflight and the trust preflight judge the same snapshot; this never
    reads the store itself. `registry.static_workflow_roles` walks
    `registry.preflight` verdicts — discovery and hashing only, never the
    exec-bearing registry build. A discovery
    fault answers True (keep gating): it is reported loudly by the trust preflight
    / ``plugins.manifests``, never swallowed into a narrower answer. Manifest-skip
    warnings are suppressed here for the same reason `_validate_plugin_trust`
    suppresses them — ``plugins.manifests`` reports them."""
    if pol.review.enabled:
        return True
    import warnings

    from .plugins import PluginError
    from .plugins.registry import static_workflow_roles

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            roles = static_workflow_roles(root, pol, grants)
        except PluginError:
            return True
    return "review" in roles


def _skill_scopes(
    project: Path, pol, root: Path, grants: GrantSet, *, review_owed: bool = False
) -> list[SkillScope]:
    """The skill scopes this run's dev-primitive adapters load from, one per distinct
    scope (:func:`skill_locate.scope_for`: the profile's project trees, plus its
    declared user roots resolved under ``[skills] user_roots``).

    Shared by the real preflight and `cmd_validate` so the two cannot drift:
    validate's verdict has to key on exactly what makes run abort. Profiles that
    fail to load are skipped rather than raising — an unknown adapter name is the
    policy loader's problem, not the skill probe's.

    Scoped to :data:`install.DEV_PRIMITIVE_ROLES`, not :data:`ROLES`: every skill
    these trees are asked about is one only a dev or review session dispatches, and
    triage's whole prompt surface ships in this wheel.

    The review role's tree is dropped when no review session can be spawned
    (`_review_tree_gated`): ``[review]`` is off and no statically-active plugin
    under `root`, judged against `grants`, binds a still-enabled
    ``role = "review"`` workflow. The predicate may over-approximate only toward
    keeping the tree gated. ``review_owed`` is a resume's persisted evidence that
    a review session can run regardless of policy: a latched
    ``salvage_refile_pending`` re-enters the review loop with ``[review]`` off, and
    a salvage that no longer applies retries as a fresh review pass. Gating stays a subset
    of what `WorktreeFlow.worktree_profiles` provisions, never equal by force:
    provisioning keeps both dev-primitive profiles regardless, since it drives
    per-CLI Stop-signal hook registration as well as seeding, and a worktree
    without the review profile would stall a review-role session on a missing
    completion signal rather than merely miss a skill."""
    return list(_scoped_profiles(project, pol, root, grants, review_owed=review_owed))


def _scoped_profiles(
    project: Path, pol, root: Path, grants: GrantSet, *, review_owed: bool = False
) -> dict[SkillScope, list[str]]:
    """:func:`_skill_scopes` with the profile names behind each scope, in order —
    validate names them on its user-root findings."""
    from .adapters.profile import ProfileError, get_profile

    roles = install.DEV_PRIMITIVE_ROLES
    if not review_owed and not _review_tree_gated(pol, root, grants):
        roles = tuple(role for role in roles if role != "review")
    scopes: dict[SkillScope, list[str]] = {}
    for name in dict.fromkeys(pol.adapter.resolved(role).name for role in roles):
        try:
            profile = get_profile(name, project)
        except ProfileError:
            continue
        scope = skill_locate.scope_for(profile, resolve_user=pol.skills.user_roots)
        scopes.setdefault(scope, []).append(name)
    return scopes


def _tree_names(scopes: list[SkillScope]) -> list[str]:
    """The distinct primary tree spellings of ``scopes``, for a finding's detail —
    a scope is not JSON, and two CLIs sharing a tree read it once."""
    return list(dict.fromkeys(scope.tree for scope in scopes))


def _report_skill_roots(
    report: ValidationReport,
    project: Path,
    pol,
    dev_profiles: dict[SkillScope, list[str]],
    opencode_versions: Mapping[str, tuple[int, int, int] | None],
    config_root: Path | None = None,
) -> None:
    """validate's user-root lines, over the same scopes the preflight gates on.

    - ``skills.root`` (ok): where each driven skill resolved, named per profile.
      Validate only, never routed through ``missing_base_skills``: the run
      preflight prints every non-problem finding there as ``warning:``.
    - ``skills.user-root-unsupported``: an opencode-http profile whose binary
      reports a 1.x server while a skill it needs resolves from a user root — the
      session spawn refuses exactly that pair.
    - ``skills.user-root-sandboxed``: a role launched with ``permission_mode =
      "sandboxed"`` whose skills resolve from a user root outside the project,
      which a sandbox may not let the session read.

    Warnings only: validate's exit code is a compatibility contract."""
    from .adapters import registry as adapter_registry
    from .adapters.profile import ProfileError, get_profile

    for scope, names in dev_profiles.items():
        label = ", ".join(names)
        for finding in install.skill_root_findings(project, [scope]):
            report.add(
                finding.check,
                finding.severity,
                f"{label}: {finding.message}",
                {"profile": label, **(finding.detail or {})},
            )
        if not scope.resolve_user:
            continue
        user_ids = install.user_root_skill_ids(project, scope)
        if not user_ids:
            continue
        for name in names:
            try:
                profile = get_profile(name, config_root or project)
            except ProfileError:
                continue
            # Keyed by the loaded profile's canonical name: a policy alias
            # (`opencode` → `opencode-http`) is what `names` carries.
            version = opencode_versions.get(profile.name)
            if (
                profile.adapter == adapter_registry.OPENCODE_HTTP
                and version is not None
                and version[0] < 2
            ):
                shown = ".".join(str(part) for part in version)
                report.warn(
                    "skills.user-root-unsupported",
                    f"{name}: opencode {shown} cannot load skills from user roots "
                    f"({', '.join(user_ids)}) — its sessions will refuse to start; "
                    f"install them per project (`npx skills add` without -g) or "
                    f"upgrade to opencode 2.x",
                    {"profile": name, "version": shown, "skills": list(user_ids)},
                )
        for role in install.DEV_PRIMITIVE_ROLES:
            cfg = pol.adapter.resolved(role)
            if cfg.name in names and cfg.permission_mode == "sandboxed":
                report.warn(
                    "skills.user-root-sandboxed",
                    f'{role} ({cfg.name}) runs with permission_mode = "sandboxed" but '
                    f"loads {', '.join(user_ids)} from a user root outside the project, "
                    f"which the sandbox may not let it read — install them per project "
                    f"(`npx skills add` without -g) if sessions cannot load them",
                    {"profile": cfg.name, "role": role, "skills": list(user_ids)},
                )


def _dev_skill_for_role(pol, paths: bmadconfig.ProjectPaths, role: str) -> str:
    """The dev-primitive skill name ``role``'s adapter would invoke, for dry-run
    previews. Mirrors `_require_base_skills`' profile→scope lookup so the
    preview and the real dispatch (``Engine._dev_skill``) resolve identically —
    a pre-rename project previews ``/bmad-dev-auto``, a post-rename one
    ``/bmad-build-auto``. An unloadable profile falls back to the legacy name;
    the run itself would fail preflight before ever dispatching."""
    from .adapters.profile import ProfileError, get_profile

    try:
        scope = skill_locate.scope_for(
            get_profile(pol.adapter.resolved(role).name, paths.config_root),
            resolve_user=pol.skills.user_roots,
        )
    except ProfileError:
        scope = None
    return install.dev_primitive_or_default(paths.project, scope)


def _unknown_adapter_kinds(project: Path, pol) -> list[str]:
    """Problem lines for each role-selected profile whose ``adapter`` names no
    registered kind — resolved against the live registry, never a hardcoded set.

    Such a profile renders a perfectly plausible dry-run preview (``_render_invocation``
    reads only ``binary``/``launch_args``/``prompt_template``) but aborts the real
    run in ``make_adapters``, which is precisely the gap the banner exists to close.
    Only the roles a run would actually build are checked; `validate` reports the
    same condition over *every* profile as an ``adapter.kind`` finding.

    A profile that will not even parse is skipped rather than reported here: the
    renderer immediately after raises the ``ProfileError`` itself, which names the
    real problem better than a derived one would."""
    from .adapters.profile import ProfileError, get_profile
    from .adapters.registry import known_adapter_kinds

    kinds = known_adapter_kinds()
    problems: list[str] = []
    for name in dict.fromkeys(pol.adapter.resolved(role).name for role in ROLES):
        try:
            profile = get_profile(name, project)
        except ProfileError:
            continue
        if profile.adapter not in kinds:
            problems.append(
                f"profile {profile.name!r} names unknown adapter kind "
                f"{profile.adapter!r} — known: {', '.join(kinds)} "
                f"(install the plugin that provides it, or fix the profile's `adapter`)"
            )
    return problems


def _permission_profile(cfg, profile: CLIProfile) -> CLIProfile | None:
    """``profile`` resolved for ``cfg.permission_mode`` (its ``bypass_args`` become
    the mode's launch args, as ``runsetup.make_adapters`` launches them), or None
    when the profile cannot run that mode — the launch refuses that itself."""
    from .adapters.profile import ProfileError

    try:
        return profile.for_permission_mode(cfg.permission_mode)
    except ProfileError:
        return None


def _report_permission_mode(
    report: ValidationReport, role: str, cfg, profile: CLIProfile, isolation: str
) -> None:
    """One `validate` finding per role for its ``adapter.permission_mode`` (#727).

    A profile that cannot run the mode on this platform FAILS
    (``adapter.permission-mode-unsupported``): the launch refuses it in
    ``runsetup.make_adapters``. Otherwise an ok posture line
    (``adapter.permission-mode``) whose isolation coupling is advisory only: a
    bypass role with no worktree isolation is pointed at the sandboxed mode when
    its profile maps one here. A Codex-family role sandboxed under worktree
    isolation needs the mode's ``linked_worktree_args`` grant: its sandbox keeps the
    linked worktree's gitdir (under the main repo's ``.git/worktrees/``) and the
    common dir read-only otherwise, so the dev skill's preflight and commit fail.
    The role is ok when its launch carries that grant (the resolved profile
    declares it, naming both ``{gitdir}`` and ``{common_dir}``, and
    ``cfg.extra_args`` is None). It warns when the grant cannot ride: the resolved
    profile declares none, or a non-None ``extra_args`` (``()`` included) replaces
    the mode's args, and the grant with them, as
    ``GenericAdapter.interactive_argv`` does. It also warns when the grant omits
    either placeholder: Codex needs both paths writable to commit, while profile
    validation accepts one, as other CLIs may need less."""
    from .adapters.profile import LINKED_WORKTREE_PLACEHOLDERS, ProfileError

    mode = cfg.permission_mode
    detail: dict[str, object] = {
        "role": role,
        "profile": profile.name,
        "mode": mode,
        "isolation": isolation,
        "platform": sys.platform,
    }
    try:
        resolved = profile.for_permission_mode(mode, platform=sys.platform)
    except ProfileError as e:
        report.fail(
            "adapter.permission-mode-unsupported",
            f"{profile.name} {role}: permission_mode {mode!r} cannot run on {sys.platform} "
            f"without prompts: {e}",
            {**detail, "error": str(e)},
        )
        return
    if mode == "bypass":
        message = f"{profile.name} {role}: bypass, unsandboxed (scm.isolation={isolation})"
        if isolation != "worktree":
            try:
                profile.for_permission_mode("sandboxed", platform=sys.platform)
            except ProfileError:
                pass
            else:
                message += '; consider adapter.permission_mode = "sandboxed"'
        report.ok("adapter.permission-mode", message, detail)
    elif isolation == "worktree" and profile.hooks.dialect == "codex-hooks-json":
        fallback = 'use scm.isolation = "none" or permission_mode = "bypass"'
        gitdir_ro = "the linked worktree's gitdir (under the main repo's .git/worktrees/)"
        common_ro = "the main repo's .git"
        read_only = f"{gitdir_ro} and {common_ro}"
        unnamed = [
            p
            for p in LINKED_WORKTREE_PLACEHOLDERS
            if not any(p in arg for arg in resolved.linked_worktree_args)
        ]
        if not resolved.linked_worktree_args:
            why = f"its [permission_modes.{mode}] declares no linked_worktree_args grant"
            fix = fallback
        elif unnamed:
            why = (
                f"its [permission_modes.{mode}] linked_worktree_args grant names no "
                f"{' or '.join(unnamed)}"
            )
            fix = f"grant both {{gitdir}} and {{common_dir}}, or {fallback}"
            if unnamed == ["{common_dir}"]:
                read_only = common_ro
            elif unnamed == ["{gitdir}"]:
                read_only = gitdir_ro
        elif cfg.extra_args is not None:
            why = (
                "adapter.extra_args replaces the mode's args, dropping their "
                "linked_worktree_args grant"
            )
            fix = f"drop extra_args, or {fallback}"
        else:
            report.ok(
                "adapter.permission-mode",
                f"{profile.name} {role}: {mode} under scm.isolation=worktree, with write "
                "grants for the linked worktree's gitdir and the main repo's .git",
                detail,
            )
            return
        report.warn(
            "adapter.permission-mode",
            f"{profile.name} {role}: {mode} under scm.isolation=worktree — {why}, so the "
            f"sandbox keeps {read_only} read-only and git add/commit fail in isolated "
            f"sessions; {fix} for this role",
            detail,
        )
    else:
        report.ok("adapter.permission-mode", f"{profile.name} {role}: {mode}", detail)


def _report_launch_probes(
    report: ValidationReport,
    pol: policy_mod.Policy,
    profile_by_name: dict[str, CLIProfile],
    project: Path,
) -> None:
    """``validate --probes``: one ``adapter.launch-probe`` finding per distinct
    launch (#727).

    Each role is probed with the argv its session launches: a non-None
    ``extra_args`` REPLACES the mode-resolved profile's ``bypass_args``, exactly
    as ``GenericAdapter.interactive_argv`` does (``()`` launches no permission
    args at all; ``None`` inherits them), so the probe gets the profile with its
    ``bypass_args`` swapped for them. Roles launching the same effective argv
    (profile, model, ``launch_args``, effective args) share one
    :func:`probe.launch_screen_probe` call. A role whose mode is unmapped is skipped —
    ``adapter.permission-mode-unsupported`` is its finding — as is any adapter
    kind but GENERIC, the one family whose first screen is a tmux pane.

    Only a dialog actually seen fails validate (``parked``). A probe that could
    not see the screen (died, launch-failed, capture-failed, unavailable) is a
    warning: no proof of a dialog, and validate's exit code is a contract."""
    from dataclasses import replace

    from . import probe as probe_mod
    from .adapters import registry as adapter_registry

    launches: dict[
        tuple[object, ...], tuple[CLIProfile, str | None, list[dict[str, str]], list[str]]
    ] = {}
    for role in ROLES:
        cfg = pol.adapter.resolved(role)
        prof = profile_by_name.get(cfg.name)
        if prof is None or prof.adapter != adapter_registry.GENERIC:
            continue
        resolved = _permission_profile(cfg, prof)
        if resolved is None:
            continue
        if cfg.extra_args is not None:
            resolved = replace(resolved, bypass_args=tuple(cfg.extra_args))
        model = cfg.model or None
        key = (resolved.name, model, resolved.launch_args, resolved.bypass_args)
        _, _, roles, from_extra = launches.setdefault(key, (resolved, model, [], []))
        roles.append({"role": role, "mode": cfg.permission_mode})
        if cfg.extra_args is not None:
            from_extra.append(role)

    isolation = pol.unit_isolation
    for resolved, model, roles, from_extra in launches.values():
        result = probe_mod.launch_screen_probe(
            resolved, binary=resolved.binary, project=project, model=model
        )
        named = ", ".join(
            f"{r['role']} {r['mode']}" + (" via extra_args" if r["role"] in from_extra else "")
            for r in roles
        )
        label = f"{resolved.name} ({named})"
        detail: dict[str, object] = {
            "profile": resolved.name,
            "roles": roles,
            # The args the probe launched in the permission slot, and which of
            # `roles` got them from `adapter.extra_args` rather than the mode.
            "args": list(resolved.bypass_args),
            "extra_args_roles": from_extra,
            "verdict": result.verdict,
            "reason": result.detail,
            "evidence": result.evidence,
            "line": result.line,
            "log_tail": result.log_tail,
            "cwd": str(project),
            "isolation": isolation,
        }
        where = (
            "; launched at the project root, not inside a session worktree"
            if isolation == "worktree"
            else ""
        )
        if result.verdict == probe_mod.LAUNCH_PARKED:
            report.fail(
                "adapter.launch-probe",
                f"{label}: the CLI showed a startup dialog an unattended session would "
                f"park on ({result.evidence!r}) — accept or configure it once by hand{where}",
                detail,
            )
        elif result.verdict == probe_mod.LAUNCH_CLEAN:
            report.ok("adapter.launch-probe", f"{label}: launch screen clean{where}", detail)
        elif result.verdict == probe_mod.LAUNCH_SKIPPED:
            report.ok(
                "adapter.launch-probe",
                f"{label}: no parked_prompt_patterns declared — nothing launched",
                detail,
            )
        else:
            tail = next(
                (ln.strip() for ln in reversed((result.log_tail or "").splitlines()) if ln.strip()),
                "",
            )
            report.warn(
                "adapter.launch-probe",
                f"{label}: launch probe could not see the screen ({result.verdict}): "
                f"{result.detail}" + (f" — {tail}" if tail else "") + where,
                detail,
            )


def _bypass_drops(cfg, profile: CLIProfile) -> tuple[str, ...]:
    """The permission tokens ``cfg.extra_args`` drops from ``profile``'s argv
    (DW-349). ``profile`` is the mode-resolved one (:func:`_permission_profile`).

    The one home of the predicate `validate` and every dry-run share: scoped to
    the bundled GENERIC kind — the only one whose argv consumes ``bypass_args``
    (an out-of-tree kind's consumption is unknowable, so it stays silent) — and
    delegating the replace rule to ``CLIProfile.missing_bypass_tokens``."""
    from .adapters import registry as adapter_registry

    if profile.adapter != adapter_registry.GENERIC:
        return ()
    return profile.missing_bypass_tokens(cfg.extra_args)


def _bypass_dropped_message(
    role: str, profile: CLIProfile, missing: tuple[str, ...], *, mode: str = "bypass"
) -> str:
    """One wording for the DW-349 warning, shared by `validate` and every dry-run.

    Names the dropped tokens AND the full permission sequence to include: on a
    partial drop (e.g. ``--permission-mode acceptEdits``) adding only the missing
    token would leave a still-broken argv. ``profile`` is mode-resolved, so under
    a non-bypass ``mode`` the sequence named is that mode's args."""
    if mode == "bypass":
        replaced, keep = f"{profile.name}'s bypass_args", "the bypass"
    else:
        replaced, keep = f"{profile.name}'s {mode} permission args", f"the {mode} mode"
    return (
        f"{role} adapter.extra_args replaces {replaced} and drops "
        f"{' '.join(missing)} — unattended sessions may stall on permission prompts; "
        f"include `{' '.join(profile.bypass_args)}` in extra_args to keep {keep}"
    )


def _sprint_launch_roles(pol) -> tuple[str, ...]:
    """The roles a SPRINT-mode story run launches: dev + review, plus the auto
    retrospective's ``retro`` session when ``gates.retrospective = "auto"``
    (DW-389). Stories mode never crosses an epic boundary, so it stays dev + review."""
    return worksource.launch_roles(worksource.SOURCE_SPRINT, pol.gates.retrospective)


def _warn_bypass_dropped(
    pol,
    project: Path,
    roles: tuple[str, ...],
    *,
    profiles: Mapping[str, CLIProfile] | None = None,
    journal: Journal | None = None,
) -> None:
    """Stderr twin of validate's ``policy.bypass-dropped`` finding (DW-349, DW-410),
    for every dry-run AND every real launch (run, sweep — auto-sweep children
    included — and resume).

    Prints one ``warning:`` line to stderr for each of ``roles`` (the roles the
    calling run type launches) whose resolved ``extra_args`` drops profile bypass
    tokens — before the schedule is printed on a dry-run, before ``engine.run()``
    on a launch. ``profiles`` (role → profile, as ``_launch_profiles`` /
    ``runsetup.resolve_profiles`` return) is the launch's frozen resolution; when
    given it is used instead of re-reading ``get_profile``, so the warning speaks
    about the bytes the run actually launches. Without it, a profile that will not
    parse is skipped silently: the renderer/composer raises the ``ProfileError``
    itself. ``journal`` (a launch only) also records one ``bypass-dropped`` event
    per hit. stderr only, rc unchanged — stdout stays the preview/render."""
    from .adapters.profile import ProfileError, get_profile

    for role in roles:
        cfg = pol.adapter.resolved(role)
        profile = profiles.get(role) if profiles is not None else None
        if profile is None:
            try:
                profile = get_profile(cfg.name, project)
            except ProfileError:
                continue
        # The mode-resolved profile; an unmapped mode is skipped here like an
        # unparseable profile — the composer refuses it itself.
        profile = _permission_profile(cfg, profile)
        if profile is None:
            continue
        if missing := _bypass_drops(cfg, profile):
            print(
                f"warning: "
                f"{_bypass_dropped_message(role, profile, missing, mode=cfg.permission_mode)}",
                file=sys.stderr,
            )
            if journal is not None:
                journal.append(
                    "bypass-dropped", role=role, profile=profile.name, missing=list(missing)
                )


def _warn_hook_relay_unregistered(
    pol,
    project: Path,
    roles: tuple[str, ...],
    *,
    profiles: Mapping[str, CLIProfile] | None = None,
    journal: Journal | None = None,
    after_silent_pause: bool = False,
) -> None:
    """Launch-time twin of validate's ``hooks.registered`` check (#752), for every
    real launch (run, sweep, resume); never a dry run.

    A session whose relay never reports a hook event runs to
    ``session_timeout_min`` instead of completing. This warns before
    that happens, once per hooked profile the launched ``roles`` resolve to (the
    same resolution as :func:`_warn_bypass_dropped`), with one stderr ``warning:``
    line naming the roles. ``journal`` also records one ``hook-relay-unregistered``
    event per affected role. It never refuses and never touches stdout or the rc.

    The wording hedges ("may be unregistered") because the check reads only the
    project hook config (:func:`install.read_relay_registration`) — the documented
    contract — while the CLI may merge hooks from user- or local-scope settings
    too.

    Under ``scm.isolation = "worktree"`` the dev primitives
    (:data:`install.DEV_PRIMITIVE_ROLES`) run in provisioned worktrees that register
    the relay themselves, so only the main-checkout roles (triage, retro) are
    checked. ``after_silent_pause`` (a resume of a run paused on a silent hook
    channel) adds that resuming will hit the same silent channel."""
    from .adapters.profile import ProfileError, get_profile

    if pol.unit_isolation == "worktree":
        roles = tuple(role for role in roles if role not in install.DEV_PRIMITIVE_ROLES)
    by_profile: dict[str, tuple[CLIProfile, list[str]]] = {}
    for role in roles:
        profile = profiles.get(role) if profiles is not None else None
        if profile is None:
            try:
                profile = get_profile(pol.adapter.resolved(role).name, project)
            except ProfileError:
                continue
        if profile.hookless:
            continue
        by_profile.setdefault(profile.name, (profile, []))[1].append(role)
    for name, (profile, profile_roles) in by_profile.items():
        problem = _relay_registration_problem(project, profile)
        if problem is None:
            continue
        message = (
            f"{', '.join(profile_roles)} ({name}): the bmad-loop hook relay may be "
            f"unregistered — {problem}. A session whose hook events never arrive runs "
            "to session_timeout_min instead of completing. This check reads only the project "
            "hook config, not user- or local-scope settings: run `bmad-loop validate`, or "
            f"register the relay in the project config with `bmad-loop init --cli {name}`."
        )
        if after_silent_pause:
            message += (
                " This run paused on a silent hook channel; resuming will hit the same"
                " silent channel unless the relay is registered."
            )
        print(f"warning: {message}", file=sys.stderr)
        if journal is not None:
            for role in profile_roles:
                journal.append("hook-relay-unregistered", role=role, profile=name, problem=problem)


def _warn_prior_sweep_closes(project: Path, run_id: str, journal: Journal) -> None:
    """Warn at a sweep's start about earlier runs that still hold sweep ledger
    closes whose code never landed (``runs.prior_sweep_closes``). Such a close
    reads ``done`` in the shared ticket store, so this sweep cannot re-bundle it.
    Only the held run can land or reopen it.

    Writes one journal row and one stderr ``warning:`` line per finding:
    ``sweep-prior-run-holds-closes`` for a held run, and
    ``sweep-prior-run-closes-unknown`` when a run or the runs dir could not be
    checked. Read-only. It never blocks or changes the new sweep, and the new
    run and live runs are skipped."""
    for row in runs.prior_sweep_closes(project, exclude=run_id):
        if row.run_id is None:
            journal.append("sweep-prior-run-closes-unknown", error=row.fault)
            print(
                "warning: could not check earlier runs for sweep ledger closes whose code "
                f"never landed: {row.fault}",
                file=sys.stderr,
            )
        elif row.fault is not None:
            journal.append("sweep-prior-run-closes-unknown", run_id=row.run_id, error=row.fault)
            print(
                f"warning: could not check run {row.run_id} for sweep ledger closes whose "
                f"code never landed: {row.fault}. If it holds any, `bmad-loop resume "
                f"{row.run_id}` lands or reopens them",
                file=sys.stderr,
            )
        else:
            journal.append(
                "sweep-prior-run-holds-closes", run_id=row.run_id, dw_ids=list(row.dw_ids)
            )
            print(
                f"warning: run {row.run_id} holds sweep ledger closes whose code never "
                f"landed ({', '.join(row.dw_ids)}). They read `done` in the shared ticket "
                f"store, so this sweep will not re-bundle them; run `bmad-loop resume "
                f"{row.run_id}` to land or reopen them",
                file=sys.stderr,
            )


def _fatal_plugin_problems(paths: bmadconfig.ProjectPaths, pol) -> list[str]:
    """The fatal plugin-trust refusals `_reject_plugin_trust` would print, as
    banner lines for `_warn_preflight_would_abort` (no stderr, never raises)."""
    from .plugins import PluginError, store
    from .plugins.registry import preflight

    grants = store.load_grants(paths.config_root)
    try:
        verdicts = preflight(paths.plugin_root, pol, grants)
    except PluginError as e:
        return [str(e)]
    return _fatal_trust_messages(verdicts, grants)


def _warn_preflight_would_abort(
    paths: bmadconfig.ProjectPaths,
    pol,
    *,
    require_stories: bool = False,
    require_tickets: bool = False,
    require_sweep: bool = False,
) -> None:
    """Dry-run honesty banner: say so when the real command would refuse to run.

    ``--dry-run`` returns before `_require_base_skills` (cmd_run/cmd_sweep), so a
    project whose skills are broken still gets a plausible-looking preview. Since
    the upstream rename that preview is actively misleading rather than merely
    incomplete: the forwarding shim IS a valid slash command, so a previewed
    ``/bmad-dev-auto`` reads fine and would HALT an unattended session on the
    shim's interactive migration gate.

    Mirrors the refusals the dry-run's early return skips past, and only those:
    the under-floor git `_reject_under_floor_git` refuses first, the finding list
    `_require_base_skills` gates on (``skills.tree-outside`` included), the #414 isolation conflict
    `_reject_isolation_conflict` refuses ahead of it, and the unregistered adapter
    kind `make_adapters` aborts on (`_unknown_adapter_kinds` — a preview reads none
    of the fields that would give the misconfiguration away).

    The git floor belongs here for the reason the dirty-tree and queue gates do
    NOT: it is a fact about the HOST, so it cannot come true between this preview
    and the real command the way cleaning a tree can. Both of its arms are
    mirrored — too old, and could not be run at all — because `cmd_run` aborts on
    each, and a banner silent on the second would promise a run guaranteed to
    exit 1. Reading the same
    sources as the gates themselves is what keeps the preview from disagreeing with
    the real command about what "runnable" means. Severity-filtered to `problem`
    for that same reason — `_require_base_skills` ignores warnings, so reporting one
    as a `FAIL:` line would promise an abort that never comes. The dirty-tree, queue
    and run-id gates are deliberately not part of this banner.

    Takes the whole :class:`~bmadconfig.ProjectPaths` rather than `project` alone
    because the #414 refusal is a fact about the two roots' relationship; every
    other probe here still reads `paths.project`, which is what `init` wrote and
    what a session's own root resolution will re-derive.

    The exit code deliberately stays 0. A dry-run is a diagnostic — refusing to
    print the schedule would withhold the very thing the operator asked for, and
    every existing caller reads rc 0 as "the preview rendered", not as "the
    project is ready". The banner goes to stderr so stdout stays the preview.

    ``require_sweep`` (the sweep dry-run) also mirrors `_require_sweep_skill`:
    the triage tree's ``bmad-loop-sweep`` is a sweep-only gate, so a story-run
    preview must not promise an abort over it. ``require_tickets`` (the tickets
    dry-run) mirrors `_require_base_skills`' ``require_tickets`` finding set and
    the tickets preflight's refusal of a parent initiative
    (`install.tickets_parent_problems`: one the isolation or retrospective setting
    cannot chain, or a child store it refuses).
    Both mirror the store-topology refusal (`_reject_store_topology`) the real
    command applies: a tickets run's store, and the store of the source a sweep
    works.

    The plugin trust preflight (`_reject_plugin_trust`, #496/#497) is mirrored too,
    fatal verdicts only: an inert never-granted plugin does not abort the launch.
    It reads the grant store the way the launch would, without its warning."""
    from .plugins import store

    trees = _skill_scopes(
        paths.config_root, pol, paths.plugin_root, store.load_grants(paths.config_root)
    )
    # Under `[skills] user_roots` a run drives a copy outside the project; say so,
    # runnable or not, so the preview names what the sessions will load.
    for found in install.skill_root_findings(paths.project, trees):
        if (found.detail or {}).get("origin") == "user":
            print(
                f"note: {found.message} — `[skills] user_roots = true` in policy.toml",
                file=sys.stderr,
            )
    problems = [
        p.message
        for p in install.missing_base_skills(paths.project, trees)
        + (
            install.missing_stories_support(paths.project, trees, skip_unresolved=True)
            if require_stories
            else []
        )
        + (
            install.missing_tickets_support(paths.project, trees, skip_unresolved=True)
            if require_tickets
            else []
        )
        + (
            install.missing_sweep_skill(paths.project, _triage_trees(paths.config_root, pol))
            if require_sweep
            else []
        )
        if p.severity == "problem"
    ]
    problems += [
        p.message
        for p in install.skill_trees_outside(
            paths.project, paths.repo_root, trees, isolation=pol.unit_isolation
        )
        if p.severity == "problem"
    ]
    if require_tickets:
        problems += [
            p.message
            for p in install.tickets_parent_problems(
                paths, pol.unit_isolation, pol.gates.retrospective
            )
        ]
    # the store the launch judges: a tickets run's, or the one a sweep works
    store_source = (
        worksource.SOURCE_TICKETS
        if require_tickets
        else _sweep_store_source(paths, pol) if require_sweep else None
    )
    if store_source is not None and (
        store := ticketstore.store_conflict(paths.project, store_source, pol.unit_isolation)
    ):
        problems.insert(0, store)
    conflict = bmadconfig.worktree_isolation_conflict(paths, pol.unit_isolation)
    if conflict is not None:
        problems.insert(0, conflict)
    try:
        if (found := verify.git_below_floor(paths.project)) is not None:
            problems.insert(0, verify.under_floor_git_message(found))
    except verify.GitError as e:
        problems.insert(0, f"git is required but could not be run: {e}")
    problems += _unknown_adapter_kinds(paths.config_root, pol)
    problems += _fatal_plugin_problems(paths, pol)
    if not problems:
        return
    print(
        "note: this preview is NOT runnable as-is — the real command aborts at preflight:",
        file=sys.stderr,
    )
    for problem in problems:
        print(f"  FAIL: {problem}", file=sys.stderr)
    print("run `bmad-loop validate` for details", file=sys.stderr)


def cmd_adapters(args: argparse.Namespace) -> int:
    """List the registered coding-CLI adapter kinds (the CLI axis's counterpart to
    `bmad-loop mux` for the transport axis) and name any out-of-tree adapter or
    profile package that failed to load. Unlike `mux`, there is no global choice
    to persist: an adapter kind is selected per profile by its `adapter` field."""
    from .adapters.profile import ProfileError, external_profile_errors, load_profiles
    from .adapters.registry import detect_adapters, external_adapter_errors

    # Loading profiles also triggers the bmad_loop.profiles entry-point scan, so a
    # broken profile package surfaces below alongside a broken adapter package.
    # A malformed project overlay is the operator's own file and aborts — this is a
    # listing command, and printing a table assembled from a profile set that
    # silently lost an entry is worse than saying which file is wrong.
    try:
        profiles = load_profiles(_project(args))
    except ProfileError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    by_kind: dict[str, list[str]] = {}
    for prof in profiles.values():
        by_kind.setdefault(prof.adapter, []).append(prof.name)

    rows = detect_adapters()
    header = ("NAME", "ORIGIN", "NEEDS MUX", "PROFILES")
    table = [
        (
            r.name,
            "builtin" if r.builtin else "external",
            "yes" if r.needs_mux else "no",
            ", ".join(sorted(by_kind.get(r.name, []))) or "-",
        )
        for r in rows
    ]
    widths = [max(len(h), *(len(row[i]) for row in table), 0) for i, h in enumerate(header)]
    for row in (header, *table):
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())
    # A profile whose adapter kind never registered (a typo, or an uninstalled
    # plugin) is invisible in the table above — name it so an operator can see the
    # dangling reference, exactly as `mux` names a failed backend package.
    known = {r.name for r in rows}
    for kind in sorted(set(by_kind) - known):
        print(
            f"warning: profile(s) {', '.join(sorted(by_kind[kind]))} reference unknown "
            f"adapter kind '{kind}' (no registered kind or plugin provides it)",
            file=sys.stderr,
        )
    for ep_name, reason in sorted(external_adapter_errors().items()):
        print(f"warning: external adapter '{ep_name}' failed to load: {reason}", file=sys.stderr)
    for ep_name, reason in sorted(external_profile_errors().items()):
        print(f"warning: external profile '{ep_name}' failed to load: {reason}", file=sys.stderr)
    print(
        "adapter kind is selected per profile by its `adapter` field "
        "(default: generic); an out-of-tree package registers new kinds via the "
        "bmad_loop.adapters + bmad_loop.profiles entry points"
    )
    return 0


def _require_base_skills(
    project: Path,
    pol,
    root: Path,
    grants: GrantSet,
    *,
    workspace_root: Path | None = None,
    require_stories: bool = False,
    require_tickets: bool = False,
    review_owed: bool = False,
) -> bool:
    """Preflight the upstream skills the orchestrator drives (the dev primitive —
    bmad-build-auto, or a complete pre-rename bmad-dev-auto — plus the review layers
    it invokes inline).

    Returns True when everything is in place; otherwise prints the problems and
    returns False so the caller can abort before spawning any session (a missing
    skill would otherwise stall as an `Unknown command` until the run times out).
    Warnings are printed but never abort — only ``problem`` findings block.
    A post-rename install left with only the forwarding shim fails here too: the
    shim's interactive migration gate would HALT the session with nothing written.

    ``require_stories`` additionally content-probes the resolved primitive for
    folder+id dispatch — stories mode needs a newer skill than sprint mode, so an
    older install must fail loudly here rather than HALT `no stories.yaml`-style at
    dispatch time. ``require_tickets`` likewise probes it for the ticket-tree
    route tickets mode dispatches through. ``review_owed`` keeps the review tree
    gated (`_skill_scopes`).

    ``workspace_root`` is a workspace's parent folder (``ProjectPaths.workspace_root``),
    where its CLI profiles and plugins are; the skills are under ``project`` either way.

    Every question is asked of the same scopes ``cmd_validate`` builds, so a skill
    resolved from a user root under ``[skills] user_roots`` passes both alike."""
    skill_trees = _skill_scopes(
        workspace_root or project, pol, workspace_root or root, grants, review_owed=review_owed
    )
    findings = install.missing_base_skills(project, skill_trees)
    # A skill linked out of the repo is refused here rather than escalated mid-run,
    # where worktree seeding would skip it.
    findings += install.skill_trees_outside(
        project, root, skill_trees, isolation=pol.unit_isolation
    )
    if require_stories:
        # missing_base_skills above reports (and refuses) an unresolved primitive
        findings += install.missing_stories_support(project, skill_trees, skip_unresolved=True)
    if require_tickets:
        findings += install.missing_tickets_support(project, skill_trees, skip_unresolved=True)
    # Severity decides. A review layer we can't statically resolve (a `when` gate,
    # an unrecognized handoff phrasing, an unparseable override) is reported and
    # then stepped over: aborting on it would be the false FAIL of #260, only now
    # on every run rather than only on validate.
    problems = [f for f in findings if f.severity == "problem"]
    for warning in (f for f in findings if f.severity != "problem"):
        print(f"warning: {warning.message}", file=sys.stderr)
    if problems:
        for problem in problems:
            print(f"FAIL: {problem.message}", file=sys.stderr)
        print("run `bmad-loop validate` for details", file=sys.stderr)
        return False
    return True


def _triage_trees(project: Path, pol) -> list[str]:
    """The skill tree the triage adapter reads — where a sweep dispatches
    ``/bmad-loop-sweep``. A list (empty or one entry) so it composes with the
    ``Sequence[str]`` probes; an unloadable profile is skipped exactly as
    :func:`_skill_scopes` skips one, since an unknown adapter name is the policy
    loader's problem, not the skill probe's.

    Separate from :func:`_skill_scopes` on purpose, not a widening of it: that
    helper's role set is the one `WorktreeFlow.worktree_profiles` provisions and
    every question it answers is a dev-primitive one (see its docstring)."""
    from .adapters.profile import ProfileError, get_profile

    try:
        return [get_profile(pol.adapter.resolved("triage").name, project).skill_tree]
    except ProfileError:
        return []


def _require_sweep_skill(project: Path, pol) -> bool:
    """Preflight the triage tree for the complete bundled ``bmad-loop-sweep`` skill.

    Returns True when it is in place; otherwise prints each problem as a ``FAIL:``
    line plus the validate hint to stderr and returns False, so every entrypoint
    that is about to dispatch ``/bmad-loop-sweep`` can refuse before any side
    effect instead of stalling each triage session at ``Unknown command``."""
    problems = install.missing_sweep_skill(project, _triage_trees(project, pol))
    if not problems:
        return True
    for problem in problems:
        print(f"FAIL: {problem.message}", file=sys.stderr)
    print("run `bmad-loop validate` for details", file=sys.stderr)
    return False


def _resolve_source(args: argparse.Namespace, pol) -> tuple[str, str]:
    """Resolve the work source this run dispatches from and its spec folder.

    ``run --spec <folder>`` forces stories mode (overrides policy); otherwise the
    run follows ``[stories].source``. Returns ``(source, spec_folder)`` — the
    folder is "" for a source without one. ``pol`` may be None (e.g. a policy that
    failed to load in ``validate``): then only an explicit ``--spec`` can move the
    run off the sprint source."""
    spec = getattr(args, "spec", None)
    if spec:
        return worksource.SOURCE_STORIES, spec
    if pol is None:
        return worksource.SOURCE_SPRINT, ""
    source = pol.stories.source
    if worksource.traits_for(source).has_spec_folder:
        return source, pol.stories.spec_folder
    return source, ""


def _stories_mode(args: argparse.Namespace, pol) -> tuple[bool, str]:
    """:func:`_resolve_source` as ``(is_stories, spec_folder)``."""
    source, spec_folder = _resolve_source(args, pol)
    return source == worksource.SOURCE_STORIES, spec_folder


def _validate_stories_folder(
    paths: bmadconfig.ProjectPaths, spec_folder: str, *, selector: str | None = None
) -> str | None:
    """Preflight the stories-mode inputs: stories.yaml parses + rules pass, SPEC.md
    (the epic spec every first dispatch loads) exists, and — when a ``--story``
    ``selector`` is given — the id is actually in the manifest. Returns a problem
    string to print, or None when OK. Catching an unknown ``--story`` here fails the
    run before it starts, instead of crashing it mid-flight in the scheduler."""
    folder = stories_mod.resolve_spec_folder(paths.project, spec_folder)
    try:
        story_set = stories_mod.load_stories(folder)
    except stories_mod.StoriesError as e:
        return f"stories mode: {e} (spec folder: {folder})"
    if not story_set.entries:
        return f"stories mode: stories.yaml has no entries: {folder}"
    if not (folder / "SPEC.md").is_file():
        return (
            f"stories mode: {folder}/SPEC.md not found — a first dispatch loads the "
            f"epic spec (the skill would HALT `no epic spec found`)"
        )
    if selector is not None and story_set.get(selector) is None:
        return (
            f"stories mode: --story id {selector!r} is not in stories.yaml — "
            f"pick one of: {', '.join(e.id for e in story_set.entries)}"
        )
    return None


def _all_resolve(project: Path, trees: list[SkillScope]) -> bool:
    """Every tree resolves a dev primitive — the precondition for a dispatch-probe ok
    line, since the probes skip an unresolved tree rather than report it."""
    return all(install.resolve_dev_primitive(project, tree) is not None for tree in trees)


def _validate_stories_queue(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    spec_folder: str,
    skill_trees: list[SkillScope],
    report: ValidationReport,
) -> None:
    """Stories-mode counterpart of ``cmd_validate``'s sprint-status gate: validate
    the ``stories.yaml`` manifest + ``SPEC.md`` and confirm the installed
    dev primitive carries the folder+id dispatch flow stories mode needs (an older
    skill would HALT at dispatch). Appends findings to ``report`` in place; the
    probe carries its own remediation text ("update the bmm module")."""
    folder = stories_mod.resolve_spec_folder(paths.project, spec_folder)
    problem = _validate_stories_folder(paths, spec_folder)
    if problem:
        report.fail("queue.stories-manifest", problem, {"spec_folder": str(folder)})
    else:
        try:
            count = len(stories_mod.load_stories(folder).entries)
            report.ok(
                "queue.stories-manifest",
                f"stories mode OK: {count} stories in {folder}/stories.yaml, SPEC.md present",
                {"spec_folder": str(folder), "stories": count},
            )
        except stories_mod.StoriesError as e:  # already validated above — defensive
            report.fail(
                "queue.stories-manifest",
                f"stories mode: {e} (spec folder: {folder})",
                {"spec_folder": str(folder)},
            )
    # cmd_validate's skills.base check reports an unresolved primitive on these same
    # trees; such a tree is skipped here, so it must also withhold the ok line.
    stories_probs = install.missing_stories_support(project, skill_trees, skip_unresolved=True)
    if skill_trees and not stories_probs and _all_resolve(project, skill_trees):
        # The total form, not `resolve_dev_primitive`: this ok line only renders when
        # the probe passed, and the probe ran against exactly this name — so an
        # unresolvable tree that somehow satisfied it is still reported as what was
        # actually read.
        probed = list(
            dict.fromkeys(
                install.dev_primitive_or_default(project, tree)
                for tree in dict.fromkeys(skill_trees)
            )
        )
        report.ok(
            "skills.stories-dispatch",
            f"{' + '.join(probed)} supports folder+id dispatch (stories mode)",
            {"trees": _tree_names(skill_trees), "dev_primitive": probed},
        )
    report.extend(stories_probs)


def _spec_closes_deferred(path: Path) -> tuple[tuple[str, ...], str | None]:
    """One story spec's ``closes_deferred:`` declaration, degrading an unreadable
    spec to an empty one — other gates own spec readability, and an advisory
    check must never be the thing that crashes the preflight it is advising."""
    try:
        raw = frontmatter.read_frontmatter(path).get("closes_deferred")
    except (OSError, UnicodeDecodeError):
        return (), None
    return deferredwork.parse_declaration(raw)


def _validate_plugin_manifests(root: Path, report: ValidationReport) -> None:
    """Parse every discovered plugin manifest the way a run will (#765).

    `root` is the code root the engine hands `PluginRegistry.build` —
    `paths.repo_root`, not necessarily the project dir.

    Without this the first reader of a malformed project `plugin.toml` was
    `PluginRegistry.build` inside `Engine.__init__` — after the run's directory,
    state and journal were already published. `load_plugins` is manifest-only
    discovery: it never imports a `[python]` module, which matters here because
    validate is the command a user runs to decide whether a checkout is safe to
    run at all. `PluginRegistry.build` would exec every allowlisted module.

    A PluginError is the whole message: every manifest fault names its source
    (the manifest path, for a project plugin). `load_plugins` stops at the first
    bad manifest, so one fault is reported per pass. A third-party manifest on an
    unsupported api_version is skipped with `warnings.warn`, which a run keeps;
    here it is captured and reported as a warning finding instead, so it neither
    leaks to stderr nor breaks the `--json` stream contract.
    """
    import warnings

    from .plugins import PluginError, load_plugins

    with warnings.catch_warnings(record=True) as skipped:
        warnings.simplefilter("always")  # the once-per-location default would drop a repeat
        try:
            manifests = load_plugins(root)
        except PluginError as e:
            manifests = None
            report.fail("plugins.manifests", str(e))
    for w in skipped:
        report.warn("plugins.manifests", f"{w.message} — skipped; a run will not load it")
    if manifests is not None:
        names = sorted(manifests)
        report.ok(
            "plugins.manifests",
            f"plugin manifests OK: {len(names)} loaded ({', '.join(names) or 'none'})",
            {"plugins": names},
        )


def _validate_plugin_trust(root: Path, project: Path, pol, report: ValidationReport) -> None:
    """Judge every discovered plugin against the operator's grants, as a launch
    will (#496/#497) — `plugins.trust`.

    `root` is the same code root `_validate_plugin_manifests` read; the grant
    store is keyed by `project`. Uses `registry.preflight`, the verdict the
    registry build reaches, so validate and a launch cannot disagree — and it
    never builds the registry: manifests and hashing only, no plugin code runs.

    A project plugin a launch would refuse is a problem whether the refusal is
    fatal (changed since its grant, granted but no longer discovered, named in
    `[plugins] enabled` without one, a granted dir that cannot be read) or inert (never granted: it silently would
    not run). An unreadable store is a problem too — a launch treats it as no
    grants. A discovery fault is skipped here: `plugins.manifests` already failed
    on it, and the manifest warnings it reports are not repeated."""
    import warnings

    from .plugins import PluginError, store
    from .plugins.grants import TrustState, fatal_message, missing_message

    grants = store.load_grants(project)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # plugins.manifests reports a skipped manifest
        try:
            roster, missing = _plugin_roster(root, pol, grants)
        except PluginError:
            return  # plugins.manifests already failed on this discovery fault
    failed = False
    if grants.fault is not None:
        failed = True
        report.fail(
            "plugins.trust",
            f"plugin grants could not be read ({grants.fault}); a launch treats this as "
            "no grants and refuses every project plugin that needs one — fix or remove "
            "the grant store",
            {"fault": grants.fault},
        )
    for m, v, row in roster:
        if not v.fatal and (not row.grant_required or v.state is TrustState.GRANTED):
            continue
        failed = True
        if v.fatal:
            msg = fatal_message(m.name, v)
        else:
            msg = (
                f'plugin "{m.name}" ({row.path}) is not granted and will not run; review '
                f"it, then run `bmad-loop plugins enable {m.name}` to grant it"
            )
        report.fail(
            "plugins.trust",
            msg,
            {
                "plugin": m.name,
                "origin": row.origin,
                "path": row.path,
                "status": row.status,
                "pinned": row.pinned_digest,
                "current": row.current_digest,
                "changed": list(row.changed),
            },
        )
    for row in missing:
        failed = True
        report.fail(
            "plugins.trust",
            missing_message(row.name, row.path),
            {
                "plugin": row.name,
                "origin": row.origin,
                "path": row.path,
                "status": row.status,
                "pinned": row.pinned_digest,
                "current": None,
                "changed": [],
            },
        )
    if not failed:
        granted = sorted(row.name for _m, _v, row in roster if row.status == "granted")
        report.ok(
            "plugins.trust",
            f"plugin grants OK: {len(granted)} granted ({', '.join(granted) or 'none'})",
            {"plugins": granted},
        )


def _validate_bundled_plugins(root: Path, project: Path, pol, report: ValidationReport) -> None:
    """Run ``validate_project`` for every enabled bundled ``[python]`` plugin, the
    self-check a run makes at engine start (`PluginRegistry.validate`) — DW-650,
    `plugins.validate`.

    `root` is the code root `_validate_plugin_manifests` read; `project` is the
    BMAD project the engine hands ``validate_project`` (``paths.project``). Only a
    manifest that discovery resolved to the packaged builtin is constructed, so a
    same-name project override is skipped (its builtin twin is not what a run
    loads), and a project or entry-point module is never imported — validate is
    the command a user runs to decide whether a checkout is safe to run.

    A rejection is a problem: ``registry.validate`` propagates it and the run
    aborts. A module that fails to construct is a warning: the registry disables
    it and the run continues, so validate must not fail where a run would not.
    Skipped when the policy failed to load (`policy` already failed) or on a
    discovery fault (`plugins.manifests` already failed)."""
    if pol is None:
        return
    import warnings

    from .plugins import PluginError, load_plugins, trust
    from .plugins.registry import bundled_plugin_instance

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # plugins.manifests reports a skipped manifest
        try:
            manifests = load_plugins(root)
        except PluginError:
            return  # plugins.manifests already failed on this discovery fault
    enabled = trust.enabled_names(pol)
    bundled = [
        m
        for name, m in sorted(manifests.items())
        if m.source == "builtin" and m.python is not None and name in enabled
    ]
    failed = False
    validated: list[str] = []
    for m in bundled:
        try:
            instance = bundled_plugin_instance(m, pol)
        except Exception as e:  # a run isolates this too; never BaseException
            report.warn(
                "plugins.validate",
                f'plugin "{m.name}" failed to load ({type(e).__name__}: {e}); a run '
                "disables it and continues without it",
                {"plugin": m.name},
            )
            continue
        try:
            instance.validate_project(pol, project)
        except PluginError as e:  # a deliberate rejection already names its plugin
            failed = True
            report.fail("plugins.validate", str(e), {"plugin": m.name})
            continue
        except Exception as e:  # the run-start check propagates any of these
            failed = True
            report.fail(
                "plugins.validate",
                f'plugin "{m.name}" self-check raised {type(e).__name__}: {e}',
                {"plugin": m.name},
            )
            continue
        validated.append(m.name)
    if not failed:
        report.ok(
            "plugins.validate",
            f"plugin self-checks OK: {len(validated)} validated ({', '.join(validated) or 'none'})",
            {"plugins": validated},
        )


def _nested_spec_files(impl: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Spec-like files ONE level below `impl` (#780): `*.md` in an immediate,
    non-symlinked subdirectory whose frontmatter carries a non-empty `status:`.

    Sprint mode's dev read-back globs only `impl` itself, so a spec kept in, say,
    `impl/stories/` is never found and the session rides to timeout. Deliberately
    broader than the adapter's `devcontract.find_nested_result_hints` (any status,
    no launch floor): this is a preflight over the layout, not a judgment about one
    session's result. Returns `(spec_like, unreadable)`: a nested `*.md` whose read
    raised, or a subdirectory that could not be listed, is returned with its fault
    rather than dropped, since it may hold the very spec the layout hides. An
    OSError while listing `impl` itself propagates, so the caller reports the fault
    instead of an empty answer."""
    if not impl.is_dir():
        return [], []
    found: list[Path] = []
    unreadable: list[tuple[Path, str]] = []
    for child in sorted(impl.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        # `Path.glob` swallows a listing fault and yields nothing, so an
        # unlistable subdirectory would pass as empty: list it explicitly.
        try:
            os.listdir(child)
        except OSError as e:
            unreadable.append((child, f"{type(e).__name__}: {e}"))
            continue
        for path in sorted(child.glob("*.md")):
            try:
                fm = frontmatter.read_frontmatter(path)
            except OSError as e:
                unreadable.append((path, f"{type(e).__name__}: {e}"))
                continue
            if frontmatter.status_of(fm):
                found.append(path)
    return found, unreadable


def _validate_nested_specs(impl: Path, report: ValidationReport) -> None:
    """Warn on a nested spec layout in sprint mode (#780). Never a failure — nothing
    here gates a run — and silent when nothing is nested, the same no-`ok`-twin
    reasoning as `policy.isolation-shared-artifact-dir`. A nested `*.md` that could
    not be read is its own warning: silence would claim a clean layout the scan
    never checked."""
    try:
        nested, unreadable = _nested_spec_files(impl)
    except OSError as e:
        report.warn(
            "queue.nested-specs",
            f"could not list subdirectories of {impl}: {type(e).__name__}: {e}",
            {"path": str(impl), "error": f"{type(e).__name__}: {e}"},
        )
        return
    if unreadable:
        shown = unreadable[:3]
        report.warn(
            "queue.nested-specs",
            f"could not read {len(unreadable)} path(s) in subdirectories of "
            f"{impl}, so they were not checked for a nested spec layout (e.g. "
            f"{'; '.join(f'{p}: {err}' for p, err in shown)})",
            {
                "path": str(impl),
                "count": len(unreadable),
                "unreadable": [{"path": str(p), "error": err} for p, err in shown],
            },
        )
    if not nested:
        return
    examples = nested[:3]
    report.warn(
        "queue.nested-specs",
        f"{len(nested)} spec-like file(s) in subdirectories of {impl} (e.g. "
        f"{', '.join(str(p) for p in examples)}); sprint-mode dev sessions only read "
        "specs directly under it — move them up, or use stories mode ([stories] "
        "source) for a stories/ layout",
        {"count": len(nested), "examples": [str(p) for p in examples]},
    )


def _validate_sprint_mode_queue(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    spec_folder: str,
    dev_trees: list[SkillScope],
    report: ValidationReport,
    probes: bool,
    pol,
) -> None:
    """``validate``'s queue checks for a sprint-status run: the ledger, the park
    records, and the sprint board itself."""
    _validate_deferred_ledger(paths, report)
    _validate_operator_registry(project, paths, report)
    try:
        ss = sprintstatus.load(paths.sprint_status)
        actionable = [s for s in ss.stories if s.status in sprintstatus.ACTIONABLE_STATUSES]
        report.ok(
            "queue.sprint-status",
            f"sprint-status OK: {len(ss.stories)} stories, {len(actionable)} actionable",
            {"stories": len(ss.stories), "actionable": len(actionable)},
        )
        if ss.unknown_keys:
            report.warn(
                "queue.sprint-status-unknown-keys",
                f"unknown keys ignored: {', '.join(ss.unknown_keys)}",
                {"unknown_keys": list(ss.unknown_keys)},
            )
        _validate_nested_specs(paths.implementation_artifacts, report)
    except sprintstatus.SprintStatusError as e:
        report.fail("queue.sprint-status", str(e))


def _validate_stories_mode_queue(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    spec_folder: str,
    dev_trees: list[SkillScope],
    report: ValidationReport,
    probes: bool,
    pol,
) -> None:
    """``validate``'s queue checks for a stories run: the manifest and the
    ledger, read against the spec folder."""
    _validate_stories_queue(project, paths, spec_folder, dev_trees, report)
    _validate_deferred_ledger(
        paths, report, source=worksource.SOURCE_STORIES, spec_folder=spec_folder
    )


def _validate_tickets_mode_queue(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    spec_folder: str,
    dev_trees: list[SkillScope],
    report: ValidationReport,
    probes: bool,
    pol,
) -> None:
    """``validate``'s queue checks for a tickets run: the initiative's
    deferred-work ledger (its ``gate:`` lines read as ticket refs), the v7 ticket
    tree's preflight (:func:`install.tickets_preflight`; the script's capability
    probe only under ``--probes``, since it executes the project's script) and the
    dev primitive's ticket route."""
    _validate_deferred_ledger(paths, report, source=worksource.SOURCE_TICKETS)
    report.extend(
        install.tickets_preflight(
            paths,
            dev_trees,
            probe_capability=probes,
            branch_per=pol.scm.branch_per if pol is not None else None,
            isolation=pol.unit_isolation if pol is not None else "none",
            extra_args_roles=(
                _store_extra_args_roles(pol, worksource.SOURCE_TICKETS) if pol is not None else ()
            ),
            sandboxed_roles=(
                _store_sandboxed_roles(pol, worksource.SOURCE_TICKETS) if pol is not None else ()
            ),
            retrospective=pol.gates.retrospective if pol is not None else None,
        )
    )
    tickets_probs = install.missing_tickets_support(project, dev_trees, skip_unresolved=True)
    if dev_trees and not tickets_probs and _all_resolve(project, dev_trees):
        probed = list(
            dict.fromkeys(
                install.dev_primitive_or_default(project, tree) for tree in dict.fromkeys(dev_trees)
            )
        )
        report.ok(
            "skills.tickets-dispatch",
            f"{' + '.join(probed)} dispatches from the ticket tree (tickets mode)",
            {"trees": _tree_names(dev_trees), "dev_primitive": probed},
        )
    report.extend(tickets_probs)


# `validate`'s queue checks, one entry per work source (held exhaustive over
# `worksource.SOURCES` by tests/test_worksource.py). The last argument is
# `validate --probes`.
_QUEUE_VALIDATORS: dict[
    str,
    Callable[
        [Path, bmadconfig.ProjectPaths, str, list[SkillScope], ValidationReport, bool, Any], None
    ],
] = {
    worksource.SOURCE_SPRINT: _validate_sprint_mode_queue,
    worksource.SOURCE_STORIES: _validate_stories_mode_queue,
    worksource.SOURCE_TICKETS: _validate_tickets_mode_queue,
}


def _validate_operator_registry(
    project: Path, paths: bmadconfig.ProjectPaths, report: ValidationReport
) -> None:
    """Report drift between the park records and the committed state they point
    at (#335, #356).

    A record is committed beside the truth it points at, but it can still
    disagree with it — a story re-driven to done, a reverted commit, a
    hand-edited spec, a record file mangled in a merge. That is only a safe
    trade if something says so out loud.

    Never a failure, always a warning, in every direction. `confirm` already
    refuses to act on a drifted entry, so nothing here gates anything; a stale
    record must not be able to block a run that would otherwise start. The
    directions carry different ids because their remedies differ: an entry the
    committed state has moved past is stale bookkeeping to discard
    (`registry-stale`), while a board sitting at `awaiting-operator` that no
    record claims (`park-record-missing`) is an obligation whose spec nothing
    can find. Before #356 that second arm was the fresh-clone NORM and shared
    `registry-stale`; now the record travels with the park's own commit, so a
    missing one is always evidence of something — a record write that failed at
    park time, a park from a version that recorded only machine-locally, a
    checkout without the park's branch, or a record deleted without confirming.

    An INTERRUPTED confirmation gets its own id rather than being reported as
    stale, because its remedy inverts: re-running `confirm` finishes it. Saying
    "the entry is stale and confirm will refuse it" about a story confirm now
    completes would be the same class of lie the state itself is."""
    parked = operatoractions.resolve(project, paths)
    for story in parked:
        if story.spec_status == operatoractions.AWAITING_OPERATOR and not story.actions:
            report.warn(
                "operator.actions-malformed",
                f"{story.story_key} is parked at awaiting-operator but its "
                f"operator_actions: declares nothing readable — `bmad-loop confirm "
                f"{story.story_key}` has no actions to acknowledge; repair the list in "
                f"{story.spec_path}",
                {"story_key": story.story_key, "spec": str(story.spec_path)},
            )
            # NO `continue`: the malformed list is about the INDEX side, and a
            # co-occurring disagreement on the committed side is a separate
            # finding with a separate remedy (repair the list vs discard the
            # entry). `committed_drift()` is the half that answers about spec and
            # board only, so the empty list is not re-reported as the drift —
            # `drift()` would collapse both into whichever it found first. The
            # sibling `_validate_closes_deferred` has the same shape and reports
            # every cause it finds, for the same reason.
            drift = story.committed_drift()
        elif story.resumable:
            # Not `registry-stale`: to `drift()` this looks stale ("its spec now
            # says status: done"), but the remedy INVERTS — re-run confirm to
            # finish it, rather than discard the entry — and `checks` splits ids
            # exactly where the remedy differs.
            report.warn(
                "operator.confirm-interrupted",
                f"{story.story_key} was confirmed but the board was never advanced: its "
                f"spec is signed off and reads done while the park entry still lists it. "
                f"`bmad-loop confirm {story.story_key}` finishes it without asking you to "
                f"acknowledge anything again",
                {"story_key": story.story_key, "board_status": story.board_status},
            )
            continue
        else:
            drift = story.drift()
        if drift is not None:
            report.warn(
                "operator.registry-stale",
                f"the park entry lists {story.story_key} as parked, but "
                f"{drift} — the entry is stale and `bmad-loop confirm "
                f"{story.story_key}` will refuse it",
                {"story_key": story.story_key, "drift": drift},
            )
    try:
        ss = sprintstatus.load(paths.sprint_status)
    except (sprintstatus.SprintStatusError, OSError, UnicodeDecodeError):
        return  # the queue gate below owns board readability — don't double-report
    indexed = {story.story_key for story in parked}
    orphans = sorted(
        s.key
        for s in ss.stories
        if s.status == operatoractions.AWAITING_OPERATOR and s.key not in indexed
    )
    if orphans:
        report.warn(
            "operator.park-record-missing",
            f"the board parks {', '.join(orphans)} at awaiting-operator, but no park "
            f"record under {operatoractions.RECORDS_REL.as_posix()}/ claims them, so "
            f"`bmad-loop confirm` cannot find their specs from this checkout. The record "
            f"travels with the park's own commit — a missing one means the record write "
            f"failed at park time (journaled as operator-index-failed), the park predates "
            f"committed records (confirm it on the machine that ran it), this checkout "
            f"lacks the branch carrying the park commit (pull it), or the record was "
            f"deleted without confirming; otherwise finish the story by hand",
            {"story_keys": orphans},
        )


def _validate_deferred_ledger(
    paths: bmadconfig.ProjectPaths,
    report: ValidationReport,
    *,
    source: str = worksource.SOURCE_SPRINT,
    spec_folder: str | None = None,
) -> None:
    """Read the deferred-work ledger once, then run every check that needs it.

    The read sits here rather than inside each check because an unreadable ledger
    is one fault, not one per reader: two checks opening the same file would
    report the same outage twice under two ids.

    A ledger that cannot be read at all is reported. Staying quiet there is not
    the same trade as staying quiet about an unparseable manifest: the manifest is
    already reported by ``queue.stories-manifest``, while nothing else in
    ``validate`` reads the ledger, so silence meant reporting success for
    preflights that checked nothing.

    The gate runs first for one reason only: an operator who has both a blocked
    story and a stale traceability field should meet the refusal before the
    advisory. Presentation, nothing more — ``_validate_closes_deferred``'s early
    return leaves *that function*, so it could never have skipped a sibling call
    here, and swapping the two lines changes no severity and no exit code.
    """
    ledger = paths.deferred_work
    # OBSERVATION arm of the ledger-read contract (DW-146), kept inline rather than
    # routed through `read_for_observation`: `validate` writes nothing, but it has
    # to REPORT the fault as a graded problem rather than degrade quietly to an
    # empty ledger — see the reasoning below. Same classification, richer response.
    # The presence probe is `stat` + `S_ISREG` INSIDE the `try` (DW-267): the
    # `is_file()` it replaced suppresses every OS error on Python 3.14 and answers
    # False, so a refused ledger read as an empty one and `validate` reported a
    # clean deferred check with the finding below unreachable. Only absence
    # (`ENOENT`/`ENOTDIR`, a present non-regular file) is the empty text; a
    # refused probe takes the same arm a refused `read_text` does. `ValueError`,
    # not `UnicodeDecodeError` (its subclass): `Path.stat` raises a plain
    # `ValueError` for an embedded NUL in the configured path and a
    # `UnicodeEncodeError` for a lone surrogate, neither an `OSError`, which
    # `is_file()` had answered False for — an observation arm attributes those
    # as a fault, never as absence, so they are the same graded problem.
    try:
        try:
            text = ledger.read_text(encoding="utf-8") if S_ISREG(ledger.stat().st_mode) else ""
        except (FileNotFoundError, NotADirectoryError):
            text = ""
    except (OSError, ValueError) as e:
        # Split from the manifest read in the checks below, which is silent for a
        # good reason that does not apply here: nothing else in `validate` reads
        # the ledger, so returning quietly reported success for preflights that
        # checked nothing, against the very file the run's closure will fail on
        # (#284 round-5 review, finding 6).
        #
        # A problem rather than a warning, escalated from the severity this id
        # carried while the read served only `closes_deferred`. The hard gate now
        # rides on the same bytes, and a warning exits 0 having evaluated no gate
        # at all — a fail-open on the one deferred check that is a refusal, and one
        # that cannot be narrowed by asking whether the project uses gates, because
        # the file that would answer is the unreadable one. `Engine._loop` refuses
        # the same way for the same reason, so preflight and dispatch agree about
        # this file instead of `validate` reporting a run that then pauses at its
        # first story. Nothing is lost by failing early: the message's last clause
        # is literal — the run's own closure reads this file too.
        report.fail(
            "deferred.ledger-unreadable",
            f"{ledger} cannot be read ({e}) — neither closes_deferred declarations nor "
            "`gate:` hard gates were checked against it, so an open entry could be "
            "gating an actionable story unseen; the run's own closure will fail the same way",
            {"ledger": str(ledger), "error": str(e)},
        )
        return
    _validate_hard_gates(paths, text, report, source=source, spec_folder=spec_folder)
    _validate_closes_deferred(paths, text, report, spec_folder=spec_folder)


def _validate_deferred_ledger_tracking(
    paths: bmadconfig.ProjectPaths, report: ValidationReport
) -> None:
    """WARN when the ledger exists but git neither tracks nor ignores it (DW-361).

    Tracked and gitignored are both decisions a project made; the third setting is
    one nobody made, and it does not stay put. `git add` takes an untracked,
    non-ignored path, so since #460 the first isolated merge that carries a ledger
    write (`_carry_story_deferred_closes`, the harvest carry) commits the whole file,
    and a non-isolated story commit's `git add -A` sweeps it up the same way. Not
    wrong, exactly — but a file entering git should not be the first anyone hears
    of the setting.

    Under git's defaults the same file also fails ``git.worktree-clean``, and
    ``run``/``sweep`` refuse a dirty tree — so there this line adds the WHICH and the
    WHY that "commit or stash" does not (and a plain `git stash` leaves an untracked
    file where it is). Where untracked files are hidden from `git status`
    (`status.showUntrackedFiles=no`) the tree reads clean, the run starts, and this is
    the only line that speaks before the commit lands.

    A warning, never a problem: nothing is lost either way.
    Silent on an absent ledger (nothing to commit yet, and every fresh project would
    otherwise print it), on one outside ``paths.repo_root`` (``commit_paths`` skips
    such a path too), and on a git fault — ``git.probe`` owns that report, and an
    advisory must not fabricate an answer git did not give. An unreadable ledger is
    already ``deferred.ledger-unreadable``; the presence probe here stays silent on
    it rather than reporting the one fault twice.
    """
    ledger = paths.deferred_work
    repo = paths.repo_root
    try:
        if not S_ISREG(ledger.stat().st_mode):
            return
        rel = ledger.resolve().relative_to(repo.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return
    try:
        if verify.path_tracked(repo, rel) or verify.path_ignored(repo, ledger):
            return
    except verify.GitError:
        return
    report.warn(
        "deferred.ledger-untracked",
        f"{ledger} is neither committed nor gitignored, so nothing has decided whether it "
        "belongs in git — left that way, bmad-loop's own commits decide (the first isolated "
        "merge that carries a ledger write, or a non-isolated story commit's `git add -A`, "
        "takes it in); commit it or add it to .gitignore to decide on purpose",
        {"ledger": str(ledger), "path": rel},
    )


def _validate_isolated_ledger_ignored(
    paths: bmadconfig.ProjectPaths, pol: policy_mod.Policy | None, report: ValidationReport
) -> None:
    """WARN when worktree isolation meets a gitignored ledger (DW-375).

    Under ``scm.isolation = "worktree"`` a gitignored ledger reaches each unit only
    as a seeded copy, shielded from the unit commit, and the post-merge carry brings
    back only the writes the engine recorded (harvested deferrals, story and bundle
    closes). Anything a session appends to that copy itself is lost at teardown;
    the run journals ``isolated-ledger-writes-uncarried`` when it happens, and this
    says so before the first run.

    The ledger need not exist yet: the hazard applies to the file the first harvest
    creates. A warning, never a problem. Silent under ``isolation = "none"``, on a
    ledger outside ``paths.repo_root`` (the worktree then shares the main file), on a
    path that exists but is not a regular file, and on a git fault (``git.probe``
    owns that report).
    """
    if pol is None or pol.unit_isolation != "worktree":
        return
    ledger = paths.deferred_work
    repo = paths.repo_root
    try:
        try:
            st = ledger.stat()
        except (FileNotFoundError, NotADirectoryError):
            st = None
        if st is not None and not S_ISREG(st.st_mode):
            return
        rel = (ledger.parent.resolve() / ledger.name).relative_to(repo.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return
    try:
        if verify.path_tracked(repo, rel) or not verify.path_ignored(repo, ledger):
            return
    except verify.GitError:
        return
    report.warn(
        "deferred.ledger-ignored-isolated",
        f'{ledger} is gitignored and scm.isolation is "worktree", so each unit works on a '
        "seeded copy and only the engine's own recorded ledger writes are carried back — "
        "entries a session writes to that copy itself are lost at teardown (journaled as "
        "isolated-ledger-writes-uncarried); track the ledger in git to keep them, except in "
        "a parallel v7 sweep, whose workers leave even a tracked ledger out of their unit "
        "commits",
        {"ledger": str(ledger), "path": rel},
    )


def _validate_hard_gates(
    paths: bmadconfig.ProjectPaths,
    text: str,
    report: ValidationReport,
    *,
    source: str = worksource.SOURCE_SPRINT,
    spec_folder: str | None = None,
) -> None:
    """FAIL when the queue would dispatch a story an unlanded ledger entry gates.

    The preflight half of a two-sided refusal: ``Engine._refuse_gated_story``
    enforces the same gate at dispatch, so a ``run`` that skipped ``validate``
    pauses instead of proceeding. This side exists to move the answer earlier —
    the operator learns before the run starts, and learns about *every* gated
    story on the queue rather than just the first one picked.

    The two must keep agreeing about what "unlanded" means (only an explicit
    ``done`` retires a gate) and about an unreadable ledger (both refuse); a
    ``validate`` that passed a run which then paused at its first story would
    teach operators to trust neither.

    A ledger entry could always *say* it blocked a story — ``HARD GATE: must land
    before 3-2`` in its reason — and saying it stopped nothing. ``run`` took the
    story off the board and drove it, and the gate was discovered afterwards, in
    the diff of work built on a leg nobody had wired. A ``gate:`` line makes the
    claim matchable and this check makes it a refusal.

    The only deferred check that is a gate rather than an advisory, and the
    severity is the whole point: the ``closes-*`` siblings describe traceability
    that is wrong, which must never block a run, while this one describes work
    that must not start, which is exactly what a non-zero exit is for.

    Silent on a ledger nobody has gated, so the zero-config output is unchanged.
    Once a gate exists the passing case reports itself — a gate that only ever
    speaks when it fires is indistinguishable, on the day it matters, from one
    nobody remembered to write.

    Tickets mode reads ``gate:`` tokens as ticket refs and its queue through the
    project's ``tickets.py next``. That spawn is the one exception to plain
    ``validate`` executing no project code, and it happens only when an unlanded
    entry carries a ticket-grammar or v6 story-key token; a ledger whose gates
    have all landed reports its ``ok`` without it.

    A v6 story-key token (``3-2``, a migrated ledger's) is resolved first through
    the ``v6_key`` the migration wrote into each ticket's ``tickets.toml`` entry,
    with the same reader (``tickettree.read_v6_key_claims``) and resolver
    (``deferredwork.partition_legacy_tokens``) the engine's gate check uses. One
    that exactly one ticket claims gates that ticket as its ``E.M`` ref would,
    reported under the token as written; any other fails as a legacy gate before
    every ticket. The claims are read only when an unlanded entry carries such a
    token and a ticket is actionable, and a tree that cannot be read for them
    fails ``probe-failed``.
    """
    grammar: deferredwork.GateGrammar = "ticket" if source == worksource.SOURCE_TICKETS else "story"
    noun = "ticket" if grammar == "ticket" else "story"
    declared = [
        (entry, deferredwork.gates(entry, grammar=grammar))
        for entry in deferredwork.parse_ledger(text)
    ]
    # v6 story keys in a ticket queue's ledger (a migrated ledger keeps them). One
    # that a single ticket's `v6_key` claims resolves to that ticket below; any
    # other pauses the run before every ticket while it stands
    # (`TicketsEngine._legacy_gate_tokens`), so it fails here rather than warns.
    legacy = {
        entry.id: stale
        for entry, _ in declared
        if grammar == "ticket" and not entry.done
        for stale in (deferredwork.legacy_story_tokens(entry),)
        if stale
    }
    for entry, entry_gates in declared:
        if entry.done:
            continue  # a landed entry gates nothing; that is what closing it means
        _report_unstructured_gate(
            entry, entry_gates, report, grammar=grammar, legacy=legacy.get(entry.id, ())
        )
    # Keyed on enforceable tokens, not on `gate:` lines: a ledger whose only gate is
    # malformed enforced nothing, and an `ok` there would be the same false all-clear
    # the warning above exists to break. Closed entries still count, deliberately —
    # the passing case has to keep speaking after the gate lands, or `ok` and "nobody
    # ever wrote a gate" become the same silence. Reading the queue sits behind this
    # test so a project that gates nothing pays neither the walk nor its failure modes.
    if not any(entry_gates.tokens for _, entry_gates in declared) and not legacy:
        return
    # Tickets mode reads its queue by executing the project's `tickets.py next`, and
    # plain `validate` otherwise executes no project code. So only an UNLANDED gate
    # pays for that spawn; landed ones still get their `ok`, from the ledger alone.
    if grammar == "ticket" and not any(
        not e.done and (g.tokens or e.id in legacy) for e, g in declared
    ):
        report.ok(
            "deferred.hard-gate",
            "deferred-work gates OK: no unlanded entry declares a gate, so the ticket "
            "queue was not read",
            {"gating_ids": []},
        )
        return
    try:
        targets = _actionable_story_keys(paths, source, spec_folder or "")
    except tickettree.TicketsError as e:
        # No `queue.*` check runs `tickets.py next`, so this one owns the outage:
        # the gates were declared and never compared, which is no all-clear.
        report.fail(
            "deferred.hard-gate",
            f"tickets.py next could not be read ({e.kind}: {e}), so the `gate:` lines in "
            f"{paths.deferred_work.name} were not compared against the startable tickets "
            f"— fix the ticket tree, then re-run `bmad-loop validate`",
            {"error": str(e), "kind": e.kind},
        )
        return
    if targets is None:
        # The queue could not be read, so nothing was compared. `queue.sprint-status`
        # and `queue.stories-manifest` already fail for it; adding an `ok` here would
        # say "no story is gated" about a queue this check never saw.
        return
    # v6 tokens one ticket's `v6_key` claims resolve to its ref; the rest stay legacy.
    # Read only when a ticket is actionable: the run reads the claims only while
    # gate-checking a picked ticket, and with no target the legacy fail is moot.
    resolved: dict[str, tuple[tuple[str, str], ...]] = {}
    unresolved: dict[str, tuple[str, ...]] = dict(legacy)
    if legacy and targets:
        try:
            claims = tickettree.read_v6_key_claims(paths.initiative_folder)
        except tickettree.TicketsV6KeyUnreadable as e:
            report.fail(
                "deferred.hard-gate",
                f"{e.path} cannot be read ({e.detail}), so the v6 story-key `gate:` tokens "
                f"in {paths.deferred_work.name} could not be resolved to tickets through "
                f"their `v6_key` — fix the file, then re-run `bmad-loop validate`",
                {"error": str(e), "kind": e.kind},
            )
            return
        for dw_id, stale in legacy.items():
            resolved[dw_id], unresolved[dw_id] = deferredwork.partition_legacy_tokens(stale, claims)
    gating = [e.id for e, g in declared if not e.done and (g.tokens or e.id in legacy)]
    gated = False
    for entry, entry_gates in declared:
        # `done`, not `not open` — the tri-state is the whole point. An entry whose
        # status the format cannot read (`status: opne`, or no status line) is not
        # evidence the work landed, and skipping it let one typo disable the gate
        # *and* emit an `ok` naming the entry as clear. Only an explicit `done`
        # retires a gate; everything else holds until someone writes that word.
        if entry.done:
            continue
        stale = unresolved.get(entry.id, ())
        if stale and targets:
            gated = True
            report.fail(
                "deferred.hard-gate",
                f"{entry.id} ({entry.title}) {_gate_status_clause(entry)} and declares v6 "
                f"story-key gate tokens that no single ticket's `v6_key` claims (none "
                f"does, or more than one) ({', '.join(stale)}) — no ticket ref matches "
                f"them, so a tickets run pauses before every ticket while it stands, "
                f"starting with {targets[0].key}. Rewrite the tokens as ticket refs "
                f"(`E.M`, an epic id or `epic-<slug>`) or as the full v6 key of one "
                f"ticket, or close the entry in {paths.deferred_work.name} "
                f"(`status: done <date>`)",
                {
                    "dw_id": entry.id,
                    "title": entry.title,
                    "story_key": targets[0].key,
                    "tokens": list(stale),
                },
            )
        for target in targets:
            story_key = target.key
            hits = [t for t in entry_gates.tokens if _gate_matches(t, target, grammar)]
            # A resolved v6 token matches through its ticket's ref, reported as written.
            via = [
                (token, ref)
                for token, ref in resolved.get(entry.id, ())
                if _gate_matches(ref, target, grammar)
            ]
            hits += [token for token, _ in via]
            if not hits:
                continue
            gated = True
            resolution = "".join(
                f"; {token} resolves to {ref} through its `v6_key`" for token, ref in via
            )
            report.fail(
                "deferred.hard-gate",
                f"{entry.id} ({entry.title}) {_gate_status_clause(entry)} and gates "
                f"{story_key} (gate: {', '.join(hits)}{resolution}) — that {noun} must not run until "
                f"the entry lands. Close it in {paths.deferred_work.name} "
                f"(`status: done <date>`), or drop the token from its `gate:` line if it "
                f"no longer blocks this work",
                {
                    "dw_id": entry.id,
                    "title": entry.title,
                    "story_key": story_key,
                    "tokens": hits,
                },
            )
    if not gated:
        report.ok(
            "deferred.hard-gate",
            f"deferred-work gates OK: no actionable {noun} is gated by an unlanded entry "
            f"({', '.join(gating) if gating else 'no unlanded gated entries'})",
            {"gating_ids": gating, "actionable": [t.key for t in targets]},
        )


@dataclass(frozen=True)
class _GateTarget:
    """One key a queue could dispatch, as :func:`_validate_hard_gates` matches
    ``gate:`` tokens against it: the key, plus a ticket's epic (its initiative id,
    ``""`` when unlisted, and its folder) for the ticket grammar's epic arms."""

    key: str
    epic_id: str = ""
    epic_slug: str = ""


def _gate_matches(token: str, target: _GateTarget, grammar: deferredwork.GateGrammar) -> bool:
    """The dispatch-side predicate for ``grammar`` (``Engine._gate_hits`` and its
    ``TicketsEngine`` override), so preflight and dispatch refuse the same keys."""
    if grammar == "ticket":
        return deferredwork.gates_ticket(
            token, target.key, epic_id=target.epic_id, epic_slug=target.epic_slug
        )
    return deferredwork.gates_story(token, target.key)


def _gate_status_clause(entry: deferredwork.DWEntry) -> str:
    """How the failure names *why* this entry still gates.

    An unreadable status is reported as what it is rather than folded into "is
    open": the remedy differs — the operator with a typo fixes the `status:` line,
    and telling them the entry "is open" sends them to close work that may already
    have landed. Naming the offending value is what makes a one-character typo
    findable in a ledger of fifty entries.
    """
    if entry.open:
        return "is open"
    if not entry.status:
        return "has no `status:` line, so it cannot be read as landed"
    return f"has an unreadable status (`{entry.status}`), so it cannot be read as landed"


def _report_unstructured_gate(
    entry: deferredwork.DWEntry,
    entry_gates: deferredwork.EntryGates,
    report: ValidationReport,
    *,
    grammar: deferredwork.GateGrammar = "story",
    legacy: tuple[str, ...] = (),
) -> None:
    """Warn about a hard gate the mechanical check cannot enforce.

    Three causes, one id, because the remedy is the same line in the same file.
    A ``HARD GATE:`` written as prose is the pre-``gate:`` convention still
    holding nothing back. A token that cannot name a story key, and a ``gate:``
    line with nothing after the colon, are that same nothing with the field's
    syntax around it — worse, because to anyone scanning the entry they read as a
    gate already in force.

    An entry carrying a valid token *and* an unenforceable one is still reported,
    and each cause is reported on its own rather than the first one winning: the
    valid half gates what it names, and the operator's belief about the other half
    is exactly the thing that goes wrong quietly. That applies to an empty line as
    much as to a malformed token — ``gate: 3-2`` followed by a bare ``gate:`` used
    to report neither, because the entry had tokens and so read as fully gated.

    A fourth cause, and the only one that is about a line the parser never saw: a
    ``gate:`` the strict field anchor misses (``Gate:``, or indented). It is a
    warning rather than an accepted gate on purpose — see :data:`_GATE_NEAR_RE`.

    Runs for every entry that is not ``done``, which is the same set the refusal
    holds against. Keying it on ``open`` instead would have left an entry with an
    unreadable status silent about a malformed token as well as about its gate.

    Under the ticket ``grammar`` the wording names ticket refs, and ``legacy`` (the
    entry's v6 story-key tokens) is left out of ``malformed``: those fail
    ``deferred.hard-gate`` instead, because the run pauses on them.
    """
    ticket = grammar == "ticket"
    noun, shape = ("ticket", "a ticket ref (`E.M`)") if ticket else ("story", "a story")
    malformed = [t for t in entry_gates.malformed if t not in legacy]
    reasons: list[str] = []
    if malformed:
        reasons.append(f"declares `gate:` tokens that cannot name {shape}: {', '.join(malformed)}")
    if entry_gates.empty == 1:
        reasons.append(f"declares an empty `gate:` line, which names no {noun}")
    elif entry_gates.empty:
        reasons.append(f"declares {entry_gates.empty} empty `gate:` lines, which name no {noun}")
    if entry_gates.near_miss:
        reasons.append(
            f"spells {entry_gates.near_miss} `gate:` line(s) in a form the field does not "
            f"read (the field is a lowercase `gate:` at the very start of a line)"
        )
    prose_only = not entry_gates.tokens and not legacy and not reasons
    if prose_only and deferredwork.declares_prose_gate(entry):
        reasons.append("declares a `HARD GATE:` in prose but carries no `gate:` line")
    if not reasons:
        return
    report.warn(
        "deferred.hard-gate-unstructured",
        f"{entry.id} ({entry.title}) {' and '.join(reasons)} — so `validate` cannot refuse "
        f"the gated {noun} and nothing holds it back; name the blocked "
        f"{'ticket refs' if ticket else 'stories'} on a `gate:` line (comma-separated) to "
        f"make the gate enforceable",
        {
            "dw_id": entry.id,
            "malformed": malformed,
            "empty": entry_gates.empty,
            "near_miss": entry_gates.near_miss,
        },
    )


def _actionable_story_keys(
    paths: bmadconfig.ProjectPaths, source: str, spec_folder: str
) -> list[_GateTarget] | None:
    """The story keys ``source``'s queue could dispatch, in queue order — one
    reader per work source in ``_ACTIONABLE_KEY_READERS``.

    ``None`` when the queue could not be read, which is not the same answer as an
    empty list: ``queue.sprint-status`` and ``queue.stories-manifest`` own queue
    readability, so this check stays quiet rather than raising — but a caller that
    read ``[]`` as "nothing is gated" would report an all-clear about a queue it
    never saw. The whole walk is inside the guard for the same reason: the
    per-story ``resolve_story_spec`` globs the filesystem too, and leaving it
    outside turned a degraded check into a traceback out of ``validate``.

    Stories mode has no status column — the manifest is a flat schedule and the
    story's own spec carries the status — so actionability comes from
    :func:`stories._classify`, the predicate the scheduler itself picks with.
    Dropping only ``done`` is not the same line the sprint board draws:
    ``ACTIONABLE_STATUSES`` is a two-element allowlist, so ``blocked`` and the
    rest are already out on that side. In stories mode a ``blocked``, sentinel,
    ambiguous or unknown-status entry is one :func:`stories.schedule` refuses to
    dispatch (``SCHEDULE_WEDGED``), so treating every non-``done`` state as
    actionable made ``validate`` exit nonzero over a gate on a story the queue
    could not run — and made the two queue modes disagree about what a gate
    refuses.

    What is shared is that per-entry predicate and deliberately NOT the scan's
    stop rule: ``schedule`` gives up at the FIRST wedged entry, and mirroring that
    here would drop every later story from this list. Two reasons not to. A wedge
    is a property of some *other* story, and ``run --story <id>`` scans that entry
    alone (``selector``), so a later story really is reachable while the wedge
    stands — while ``validate`` takes no story selector and so cannot know which
    run is coming. And stopping would let one blocked entry near the top of a
    manifest silence the gate check for everything below it, which is the failure
    this check exists to prevent, arriving by a quieter route than the one it
    fixed. Over-reporting a real gate on a story that needs an unrelated
    resolution first is the cheaper wrong answer, and dispatch still refuses
    independently.
    """
    return _ACTIONABLE_KEY_READERS[source](paths, spec_folder)


def _actionable_sprint_keys(
    paths: bmadconfig.ProjectPaths, spec_folder: str
) -> list[_GateTarget] | None:
    """Sprint half of :func:`_actionable_story_keys`: the board's actionable keys."""
    try:
        ss = sprintstatus.load(paths.sprint_status)
    except (sprintstatus.SprintStatusError, OSError, UnicodeDecodeError):
        return None
    return [_GateTarget(s.key) for s in ss.stories if s.status in sprintstatus.ACTIONABLE_STATUSES]


def _actionable_stories_keys(
    paths: bmadconfig.ProjectPaths, spec_folder: str
) -> list[_GateTarget] | None:
    """Stories half of :func:`_actionable_story_keys`: the manifest entries the
    scheduler's per-entry predicate calls actionable."""
    keys: list[_GateTarget] = []
    try:
        folder = stories_mod.resolve_spec_folder(paths.project, spec_folder)
        for entry in stories_mod.load_stories(folder).entries:
            state = stories_mod.resolve_story_spec(folder, entry.id)
            if stories_mod._classify(state) != "actionable":
                continue
            keys.append(_GateTarget(entry.id))
    except (OSError, UnicodeDecodeError, stories_mod.StoriesError):
        return None
    return keys


def _actionable_ticket_keys(
    paths: bmadconfig.ProjectPaths, spec_folder: str
) -> list[_GateTarget] | None:
    """Tickets half of :func:`_actionable_story_keys`: the refs of the active
    initiative's ``ready_to_start`` and ``in_progress`` rows, in ``next`` order,
    each with its epic. ``ready_to_refine`` and hitl-free checks are the pick's
    business; backlog rows are never dispatched. Runs the project's ``tickets.py
    next`` (unpinned: ``validate`` reads the live initiative), so it is reached
    only when the ledger declares a gate; a fault raises
    :class:`~bmad_loop.tickettree.TicketsError` for the caller to report, since no
    ``queue.*`` check reads ``next``."""
    view = tickettree.TicketTree(paths.project).next()
    targets: list[_GateTarget] = []
    for row in (*view.ready_to_start, *view.in_progress):
        if not row.ref:
            continue
        epic_id, dot, _ = row.ref.partition(".")
        targets.append(_GateTarget(row.ref, epic_id if dot else "", row.epic))
    return targets


_ACTIONABLE_KEY_READERS: dict[
    str, Callable[[bmadconfig.ProjectPaths, str], list[_GateTarget] | None]
] = {
    worksource.SOURCE_SPRINT: _actionable_sprint_keys,
    worksource.SOURCE_STORIES: _actionable_stories_keys,
    worksource.SOURCE_TICKETS: _actionable_ticket_keys,
}


def _validate_closes_deferred(
    paths: bmadconfig.ProjectPaths,
    text: str,
    report: ValidationReport,
    *,
    spec_folder: str | None = None,
) -> None:
    """Warn when a story declares ``closes_deferred:`` ids the deferred-work
    ledger does not carry, or declares them in a shape nothing can read (#234).

    At clean close the orchestrator flips each declared id to ``status: done
    <date>`` + a ``resolution:`` line. An id that names no entry — a typo, or an
    entry reworded/renumbered since the spec was written — annotates nothing, and
    the run says so only in the journal, where nobody looks until the retro that
    the annotation exists to spare. Saying it at preflight is the whole point:
    the declaration is fixable before the run, not after.

    Runs in **both** queue modes, because the declaration exists in both. With
    ``spec_folder`` (stories mode) each manifest entry is checked together with
    its id-resolved spec, unioned — the manifest half is what makes this genuinely
    a *pre*-flight, since those ids are readable before the story has ever been
    dispatched. Without it (sprint mode) the story specs already sitting in the
    artifacts dir are scanned instead; those are written by `create-story` ahead
    of the run, which is exactly while a typo is still cheap to fix. Reporting
    only in stories mode left sprint-mode operators with nothing but a journal
    line after the fact.

    An id present but already ``done`` is a declaration a prior run already
    satisfied (a resume re-drives the same close), so it stays silent — the same
    classification the engine's close hook makes, for the same reason. Everything
    else it can journal is reported here: an absent id, an id whose ledger entry
    carries neither an ``open`` nor a ``done`` status (nothing will be marked, and
    the remedy is in the ledger rather than in the declaration), and a
    wrong-container declaration, which names real intent that would otherwise
    close nothing and say nothing. Covering only two of the three left the third
    to be discovered in the journal after the run it should have preceded.

    Never a failure. The annotation is traceability, not a gate, so a stale
    reference must not be able to block a run that would otherwise start.
    ``text`` is the ledger snapshot :func:`_validate_deferred_ledger` already
    read; an unreadable ledger never reaches here.
    """
    ledger = paths.deferred_work
    try:
        sources = (
            _stories_declarations(paths, spec_folder)
            if spec_folder is not None
            else _sprint_declarations(paths)
        )
    except (OSError, UnicodeDecodeError, stories_mod.StoriesError):
        # An unparseable manifest is already a `queue.stories-manifest` failure from
        # the gate above — don't double-report it.
        return
    for label, ids, error in sources:
        if error:
            report.warn(
                "deferred.closes-malformed",
                f"{label} declares closes_deferred in a shape that cannot be read: "
                f"{error} — nothing will be marked resolved for it",
                {"source": label, "error": error},
            )
        declared = deferredwork.classify(text, ids)
        if declared.malformed:
            malformed = list(declared.malformed)
            report.warn(
                "deferred.closes-entry-unreadable",
                f"{label} declares closes_deferred ids whose {ledger.name} entries carry "
                f"neither an `open` nor a `done` status: {', '.join(malformed)} — nothing "
                "will be marked resolved for them until the entry status is repaired",
                {"source": label, "dw_ids": malformed},
            )
        if declared.unknown:
            unknown = list(declared.unknown)
            report.warn(
                "deferred.closes-unknown",
                f"{label} declares closes_deferred ids that are not in "
                f"{ledger.name}: {', '.join(unknown)} — nothing will be marked "
                f"resolved for them (typo, or a renumbered/reworded entry?)",
                {"source": label, "unknown_ids": unknown},
            )


def _stories_declarations(
    paths: bmadconfig.ProjectPaths, spec_folder: str
) -> list[tuple[str, tuple[str, ...], str | None]]:
    """Per manifest entry: the union of its ``stories.yaml`` ids and its
    id-resolved spec's, deduped across both channels."""
    folder = stories_mod.resolve_spec_folder(paths.project, spec_folder)
    out = []
    for entry in stories_mod.load_stories(folder).entries:
        ids = list(entry.closes_deferred)
        error = None
        state = stories_mod.resolve_story_spec(folder, entry.id)
        if state.kind == stories_mod.KIND_PRESENT and state.path is not None:
            spec_ids, error = _spec_closes_deferred(state.path)
            ids += spec_ids
        out.append((f"story {entry.id}", tuple(dict.fromkeys(ids)), error))
    return out


def _sprint_declarations(
    paths: bmadconfig.ProjectPaths,
) -> list[tuple[str, tuple[str, ...], str | None]]:
    """Sprint mode has no manifest, so the declarations that exist yet are the
    ones in story specs already on disk — the flat ``*.md`` layout the artifacts
    dir holds."""
    impl = paths.implementation_artifacts
    if not impl.is_dir():
        return []
    out = []
    for path in sorted(impl.glob("*.md")):
        if path == paths.deferred_work:
            continue
        ids, error = _spec_closes_deferred(path)
        if ids or error:
            out.append((f"spec {path.name}", ids, error))
    return out


def _warn_unknown_keys(ss: sprintstatus.SprintStatus) -> None:
    """Surface sprint-status keys the parser could not classify. Silently
    dropping one reads to the operator as "that story is done, or not mine to
    do" (issue #144) — so `run`/`--dry-run` say it out loud; the journal's
    ``sprint-status-unknown-keys`` event stays the durable record."""
    if ss.unknown_keys:
        print(
            f"warning: ignoring unparseable sprint-status keys: {', '.join(ss.unknown_keys)}",
            file=sys.stderr,
        )


def _preflight_sprint_queue(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int | None:
    """``run``'s queue preflight for a sprint-status run: the board parses and the
    ``--epic`` / ``--story`` selection resolves. An exit code refuses the run."""
    try:
        ss = sprintstatus.load(paths.sprint_status)
        _warn_unknown_keys(ss)
        sprintstatus.select_actionable(ss, args.epic, args.story)
    except sprintstatus.SprintStatusError as e:
        print(e, file=sys.stderr)
        return 1
    return None


def _preflight_stories_queue(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int | None:
    """``run``'s queue preflight for a stories run: the manifest and SPEC.md pass
    and the ``--story`` selector names an entry. An exit code refuses the run."""
    problem = _validate_stories_folder(paths, spec_folder, selector=args.story)
    if problem:
        print(problem, file=sys.stderr)
        return 1
    return None


def _preflight_tickets_queue(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int | None:
    """``run``'s queue preflight for a tickets run: :func:`_check_tickets_preflight`."""
    del args, spec_folder
    return _check_tickets_preflight(paths, pol)


def _check_tickets_preflight(paths: bmadconfig.ProjectPaths, pol) -> int | None:
    """The v7 tree's checks for a tickets run, at launch and on resume
    (:func:`install.tickets_preflight`, the script's capability probe included —
    the run executes the script anyway). Warnings print; a problem refuses the
    run."""
    findings = install.tickets_preflight(
        paths,
        [],
        probe_capability=True,
        branch_per=pol.scm.branch_per,
        isolation=pol.unit_isolation,
        extra_args_roles=_store_extra_args_roles(pol, worksource.SOURCE_TICKETS),
        sandboxed_roles=_store_sandboxed_roles(pol, worksource.SOURCE_TICKETS),
        retrospective=pol.gates.retrospective,
    )
    for warning in (f for f in findings if f.severity == "warning"):
        print(f"warning: {warning.message}", file=sys.stderr)
    problems = [f for f in findings if f.severity == "problem"]
    if not problems:
        return None
    for problem in problems:
        print(f"FAIL: {problem.message}", file=sys.stderr)
    print("run `bmad-loop validate --probes` for details", file=sys.stderr)
    return 1


# `run`'s queue preflight, one entry per work source (held exhaustive over
# `worksource.SOURCES` by tests/test_worksource.py).
_RUN_PREFLIGHTS: dict[
    str, Callable[[bmadconfig.ProjectPaths, Any, argparse.Namespace, str], int | None]
] = {
    worksource.SOURCE_SPRINT: _preflight_sprint_queue,
    worksource.SOURCE_STORIES: _preflight_stories_queue,
    worksource.SOURCE_TICKETS: _preflight_tickets_queue,
}


def cmd_run(args: argparse.Namespace) -> int:
    if (rc := _reject_bad_run_id(args.run_id)) is not None:
        return rc
    worker = _worker_args(args)
    if isinstance(worker, int):
        return worker
    if worker is not None:
        return _cmd_run_worker(args, worker)
    project = _project(args)
    pol = policy_mod.load(_policy_path(project))
    source, spec_folder = _resolve_source(args, pol)
    traits = worksource.traits_for(source)
    tickets = source == worksource.SOURCE_TICKETS
    if not tickets and isinstance(args.epic, str):
        # `_epic_selector` lets a non-integer through for tickets mode only; every
        # other source keeps the exit code argparse's `type=int` gave it, ahead of
        # any project read as argparse's was.
        print(
            f"error: argument --epic: invalid int value: {args.epic!r} "
            "(an epic slug selects only in tickets mode)",
            file=sys.stderr,
        )
        return ExitCode.USAGE
    if getattr(args, "spec", None) and (n := pol.scm.max_parallel) > 1:
        # Ahead of the --dry-run branch on purpose: a preview of a run that would
        # be refused misleads. loads() holds max_parallel > 1 to a tickets source,
        # but --spec switches this run to stories mode past the policy.
        print(
            "error: run --spec runs stories mode, which builds one story at a time; "
            f'[scm] max_parallel = {n} needs [stories] source = "tickets" '
            "(set max_parallel = 1 to use --spec)",
            file=sys.stderr,
        )
        return ExitCode.USAGE
    paths = bmadconfig.load_paths(project, want_tickets=tickets)

    if not tickets and not traits.has_epics and args.epic is not None:
        # stories mode dispatches the manifest's single flat schedule; StoriesEngine
        # nulls epic_filter, so --epic has no effect. Warn rather than silently drop
        # it, so a caller who passed both (e.g. `run --spec ... --epic 3`) isn't
        # surprised by an unfiltered run. Use --story to scope to one id.
        print(
            "note: --epic is ignored in stories mode; use --story to filter to one id",
            file=sys.stderr,
        )

    if pol.workspace.enabled:
        print(_workspace_line(pol, paths))
    if args.dry_run:
        return _dry_run(paths, pol, args, source, spec_folder)

    # The HOST refusal leads the configuration ones: an under-floor git is a fact
    # about the machine that no edit to policy.toml can answer, so telling the
    # operator to fix their isolation setting first would send them at the wrong
    # problem. Everything else in this block would be refused again anyway.
    if (rc := _reject_under_floor_git(paths.project)) is not None:
        return rc

    # First of the configuration refusals (`_reject_bad_run_id` and the two loaders
    # above can abort earlier), and deliberately before the queue and worktree-clean
    # gates: this one says the configuration cannot run at all, so making the
    # operator clear a dirty tree or fix a story key first would only delay the
    # same abort.
    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    if (rc := _reject_store_topology(project, pol, source)) is not None:
        return rc

    if (rc := _RUN_PREFLIGHTS[source](paths, pol, args, spec_folder)) is not None:
        return rc
    parent = _chain_parent(paths) if tickets else None
    if isinstance(parent, int):
        return parent
    scope = tickets_source.EVERYTHING
    launch_paths = paths
    plugin_grants: GrantSet | None = None
    start_log = _ChainStartLog()
    if parent is not None:
        # A parent initiative has no tickets of its own: the run builds its children,
        # one run each, starting with the first one `next <parent>` can start.
        if args.epic is not None or args.story:
            print(_chain_selector_refusal(parent), file=sys.stderr)
            return 1
        # The launch gates that do not depend on the child run ahead of the start
        # close, so a run they refuse has written and committed nothing.
        gated = _launch_gates(project, paths, pol, source)
        if isinstance(gated, int):
            return gated
        plugin_grants = gated
        try:
            # A child a stopped, interrupted or crashed chain left drained and open,
            # or one drained outside the chain, is closed first so its dependents
            # are ready for the pick.
            owed = _close_drained_children(project, paths, pol, parent, start_log)
            pick = None if owed is not None else _chain_pick(project, paths, parent)
        except (tickettree.TicketsError, ValueError) as e:
            print(f"tickets mode: initiative chain {parent}: {e}", file=sys.stderr)
            return 1
        if pick is None:
            print(
                f"initiative chain {parent}: ends (store-commit-failed): {owed} — commit "
                "it, then run again",
                file=sys.stderr,
            )
            return 1
        if pick.child is None:
            print(_chain_end_line(parent, pick.end or "", pick))
            return 0
        print(f"initiative chain {parent}: building {pick.child.slug}{_passed_over_note(pick)}")
        launch_paths = paths.with_initiative(pick.child.slug)
    elif tickets:
        resolved = _resolve_ticket_scope(_selector_ticket_tree(paths.project), args)
        if isinstance(resolved, int):
            return resolved
        scope = resolved

    launched = _launch_run(
        project,
        launch_paths,
        pol,
        args,
        source=source,
        spec_folder=spec_folder,
        scope=scope,
        parent_initiative=parent,
        plugin_grants=plugin_grants,
    )
    if isinstance(launched, int):
        return launched
    start_log.replay(launched.journal)
    summary = launched.engine.run()
    print(summary.render())
    return _drive_initiative_chain(project, paths, pol, launched)


@dataclass(frozen=True)
class WorkerArgs:
    """A validated hidden worker launch (`workerrun`): the coordinator run id, the
    ticket unit, the full dispatch-base sha, and the slot pair from the env."""

    worker_of: str
    unit: str
    base: str
    slot: int
    slots: int


def _worker_args(args: argparse.Namespace) -> WorkerArgs | int | None:
    """Read and validate the hidden ``--worker-of`` / ``--worker-unit`` /
    ``--worker-base`` triple. None when none is given (an ordinary run); the
    validated :class:`WorkerArgs`; or :attr:`ExitCode.USAGE` after printing why.

    The slot pair comes from the process env (``BMAD_LOOP_SLOT`` /
    ``BMAD_LOOP_SLOTS``, set by the coordinator), never from flags. The engine
    persists it and lays it over every operator command's env itself
    (`childrun.install_env_overlay`), so ``[verify]`` children see it on a resume
    from any shell too."""
    worker_of = getattr(args, "worker_of", None)
    unit = getattr(args, "worker_unit", None)
    base = getattr(args, "worker_base", None)
    if worker_of is None and unit is None and base is None:
        return None

    def usage(msg: str) -> int:
        print(f"error: {msg}", file=sys.stderr)
        return ExitCode.USAGE

    if not worker_of or not unit or not base:
        return usage("--worker-of, --worker-unit and --worker-base go together")
    clashing = [
        flag
        for flag, given in (
            ("--epic", getattr(args, "epic", None) is not None),
            ("--story", bool(getattr(args, "story", None))),
            ("--max-stories", getattr(args, "max_stories", None) is not None),
            ("--spec", bool(getattr(args, "spec", None))),
            ("--dry-run", bool(getattr(args, "dry_run", False))),
        )
        if given
    ]
    if clashing:
        return usage(f"a worker run takes no {', '.join(clashing)}")
    if not runs.is_valid_run_id(worker_of):
        return usage(f"invalid --worker-of {worker_of!r}: not a run id")
    if not workerrun.is_full_sha(base):
        return usage(f"invalid --worker-base {base!r}: expected a full lowercase commit sha")
    try:
        slot_pair = envvars.worker_slot_env()
    except ValueError as e:
        return usage(f"a worker run's slot env is malformed: {e}")
    if slot_pair is None:
        return usage(f"a worker run needs {envvars.SLOT} and {envvars.SLOTS} on its environment")
    slot, slots = slot_pair
    return WorkerArgs(worker_of=worker_of, unit=unit, base=base, slot=slot, slots=slots)


def _worker_sweep_factory(trigger: str, *, started: Callable[[], None]) -> None:
    """The `engine.SweepFactory` a worker run is composed with: a worker never
    sweeps (run-level work is its coordinator's), so reaching one is a bug."""
    raise workerrun.WorkerIntegrationRefused("a worker run never starts a sweep")


def _pinned_config_digest(
    project: Path, run_id: str, state_digest: str, *, consequence: str
) -> str:
    """Run ``run_id``'s trusted host-exec config baseline: the out-of-tree stamp
    (`runs.read_trusted_config_digest`), else the copy in its state.json
    (``state_digest``) when the state root holds none. A read FAULT takes the same
    fallback but says so on stderr, ending with ``consequence`` — the
    session-writable copy must never silently answer for the trusted one
    (`_resume_paused_run` states the full reasoning)."""
    pinned, digest_fault = runs.read_trusted_config_digest(project, run_id)
    if digest_fault is not None:
        print(
            f"warning: run {run_id}: the trusted host-exec config baseline could"
            f" not be read ({digest_fault}); falling back to the copy in state.json,"
            f" which the driven session can rewrite — {consequence}",
            file=sys.stderr,
        )
    return state_digest if pinned is None else pinned


def _worker_isolation_refusal(pol) -> str | None:
    """Why a worker run (`workerrun`) cannot run under ``pol``, or None. A worker
    builds only in its own worktree: under any other isolation its unit would be
    driven in the main checkout its coordinator's integration lane writes. Asked
    at launch and on every resume, ahead of any write."""
    if pol.scm.isolation == "worktree":
        return None
    return f'a worker run needs [scm] isolation = "worktree" (policy has {pol.scm.isolation!r})'


def _cmd_run_worker(args: argparse.Namespace, w: WorkerArgs) -> int:
    """Launch a parallel fan-out WORKER run (`workerrun`): one ticket unit, built
    to BUILT on the coordinator's pinned dispatch base, and nothing else.

    The coordinator ran the tickets preflight, the store-topology refusal, the
    pick-time admission gates and the worktree-clean check; its integration lane
    may be writing the main checkout right now, so the worker re-runs only the
    host and configuration gates (`_launch_gates(..., worker=True)`). It refuses a
    coordinator that cannot coordinate (`workerrun.parent_refusal`), a non-worktree
    isolation, a dispatch base that is not a commit, and a config digest that
    drifted from the coordinator's trusted baseline — siblings must all run the
    config the coordinator launched under — all before any run dir is minted.
    Composed straight through `runsetup.compose_run` (not `_launch_run`, whose
    chained-child checks the re-rooted paths already answer). A v7 sweep
    coordinator's worker builds one bundle instead (`_cmd_run_sweep_worker`). Exit 1
    when the run crashed, else 0; the coordinator reads ``worker-outcome.json``,
    never the exit code."""
    project = _project(args)
    pol = policy_mod.load(_policy_path(project))
    try:
        parent = load_state(runs.run_dir_for(project, w.worker_of))
    except Exception as e:  # noqa: BLE001 — any unreadable coordinator state refuses
        print(f"error: cannot read coordinator run {w.worker_of}: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    if (refusal := workerrun.parent_refusal(parent)) is not None:
        print(f"error: cannot start a worker of {w.worker_of}: {refusal}", file=sys.stderr)
        return ExitCode.FAILURE
    gated_run = _worker_gates(project, pol, parent, w)
    if isinstance(gated_run, int):
        return gated_run
    paths, gated, profiles, digest = gated_run
    if parent.run_type == "sweep":
        return _cmd_run_sweep_worker(args, w, project, pol, parent, gated_run)
    composed = runsetup.compose_run(
        project=project,
        paths=paths,
        policy=pol,
        run_id=args.run_id,
        epic_filter=None,
        story_filter=w.unit,
        max_stories=1,
        source=worksource.SOURCE_TICKETS,
        spec_folder="",
        sweep_factory=_worker_sweep_factory,
        make_adapters=_make_adapters,
        engine_cls=Engine,
        stories_engine_cls=StoriesEngine,
        tickets_engine_cls=TicketsEngine,
        trusted_config_digest=digest,
        profiles=profiles,
        plugin_grants=gated,
        worker=workerrun.WorkerSeed.from_parent(
            parent, unit=w.unit, base=w.base, slot=w.slot, slots=w.slots
        ),
    )
    print(f"run {composed.run_id} starting (worker of {w.worker_of}, slot {w.slot}/{w.slots})")
    summary = composed.engine.run()
    print(summary.render())
    return ExitCode.FAILURE if summary.crashed else ExitCode.OK


def _worker_gates(
    project: Path, pol, parent: RunState, w: WorkerArgs
) -> tuple[bmadconfig.ProjectPaths, GrantSet, Any, str] | int:
    """The gates every worker launch runs once its coordinator was accepted
    (`workerrun.parent_refusal`), tickets and sweep alike, in order: worktree
    isolation, the coordinator's re-rooted paths, the git floor, the isolation
    conflict, the dispatch base, `_launch_gates(..., worker=True)` with the tickets
    source, the coordinator's config-digest pin and its plugin-grants pin. Returns
    ``(paths, grants, profiles, digest)`` for the composition, or an rc to abort
    with; nothing is minted before every gate passed."""
    if (refusal := _worker_isolation_refusal(pol)) is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return ExitCode.FAILURE
    try:
        paths = runs.paths_for_state(
            bmadconfig.load_paths(project, want_tickets=runs.resolves_as_tickets(parent)), parent
        )
    except (ValueError, bmadconfig.BmadConfigError) as e:
        print(f"error: cannot root a worker of {w.worker_of}: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    if (rc := _reject_under_floor_git(paths.project)) is not None:
        return rc
    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    try:
        resolved = verify.rev_parse_revision(paths.repo_root, w.base)
    except verify.GitError:
        resolved = None
    if resolved != w.base:
        print(
            f"error: dispatch base {w.base} is not a commit in {paths.repo_root}",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    gated = _launch_gates(project, paths, pol, worksource.SOURCE_TICKETS, worker=True)
    if isinstance(gated, int):
        return gated
    profiles = _launch_profiles(pol, project)
    digest = _trusted_config_digest(pol, project, profiles=profiles)
    # No fallback to the coordinator's state.json copy here: a worker launches
    # unattended, so no operator would read the warning a resume prints. A live
    # coordinator always holds a stamp (launch and every resume write one), so an
    # absent or unreadable one means its baseline cannot be vouched for.
    pinned, digest_fault = runs.read_trusted_config_digest(project, w.worker_of)
    if pinned is None:
        why = digest_fault or "no stamp in the state root"
        print(
            f"error: coordinator run {w.worker_of}: the trusted host-exec config "
            f"baseline could not be read ({why}); stop and resume the coordinator "
            "to re-stamp it",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    if pinned != digest:
        print(
            f"error: policy or profiles changed since coordinator run {w.worker_of} "
            "started (config digest mismatch); restore them or stop and relaunch the "
            "coordinator",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    if (refusal := _worker_grants_refusal(project, w.worker_of, gated)) is not None:
        print(f"error: coordinator run {w.worker_of}: {refusal}", file=sys.stderr)
        return ExitCode.FAILURE
    return paths, gated, profiles, digest


def _cmd_run_sweep_worker(
    args: argparse.Namespace,
    w: WorkerArgs,
    project: Path,
    pol,
    parent: RunState,
    gated_run: tuple[bmadconfig.ProjectPaths, GrantSet, Any, str],
) -> int:
    """A v7 sweep coordinator's WORKER run (`workerrun`): one bundle, built to
    BUILT on the pinned dispatch base from the coordinator's placeholder task.

    `_cmd_run_worker` already ran every worker gate (`_worker_gates`); this composes
    through `runsetup.compose_sweep(worker=...)`, which forces one unprompted
    cycle of one bundle and freezes those options in ``sweep.json`` for a resume.
    The bundle key rides ``--worker-unit``: the argv contract is the tickets
    worker's. Exit 1 when the run crashed, else 0; the coordinator reads
    ``worker-outcome.json``, never the exit code."""
    paths, gated, profiles, digest = gated_run
    composed = runsetup.compose_sweep(
        project=project,
        paths=paths,
        policy=pol,
        run_id=args.run_id,
        prompting=False,
        decisions_only=False,
        max_bundles=1,
        repeat=False,
        max_cycles=1,
        trigger="worker",
        make_adapters=_make_adapters,
        sweep_engine_cls=SweepEngine,
        trusted_config_digest=digest,
        profiles=profiles,
        plugin_grants=gated,
        worker=workerrun.WorkerSeed.from_parent(
            parent, unit=w.unit, base=w.base, slot=w.slot, slots=w.slots
        ),
    )
    print(f"sweep {composed.run_id} starting (worker of {w.worker_of}, slot {w.slot}/{w.slots})")
    summary = composed.engine.run()
    print(summary.render())
    return ExitCode.FAILURE if summary.crashed else ExitCode.OK


def _worker_grants_refusal(project: Path, coordinator: str, grants: GrantSet) -> str | None:
    """Why a worker of ``coordinator`` may not run under ``grants`` (the store as
    this launch read it), or None.

    The worker launches unattended, so it never trusts the store on its own: a
    session can write it between the coordinator's launch and this one, and the
    worker would then load a project plugin no human approved. It runs only the
    grant set the coordinator stamped when it was launched or resumed
    (``runs.write_trusted_grants_digest``), so siblings all run one set. A
    missing or unreadable stamp refuses, as the config baseline does: there is no
    in-tree copy to fall back to."""
    from .plugins.grants import grants_digest

    pinned, fault = runs.read_trusted_grants_digest(project, coordinator)
    if pinned is None:
        return (
            f"its launch plugin grants could not be read ({fault or 'no stamp in the state root'})"
            "; stop and resume the coordinator to re-stamp them"
        )
    if pinned != grants_digest(grants):
        return (
            "plugin grants changed since it started (grant digest mismatch); restore "
            "them or stop and resume the coordinator"
        )
    return None


def _launch_run(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    pol,
    args: argparse.Namespace,
    *,
    source: str,
    spec_folder: str,
    scope: tickets_source.PickScope,
    parent_initiative: str | None = None,
    plugin_grants: GrantSet | None = None,
) -> runsetup.ComposedRun | int:
    """Launch one run whose gates :func:`cmd_run` already passed (git floor,
    isolation, store topology, the source preflight, the ticket scope): the
    :func:`_launch_gates`, the config pin, and :func:`runsetup.compose_run`.
    Returns the composed run, ready for ``engine.run()``, or an rc to abort with.

    ``parent_initiative`` is set only for a chained child run: ``paths`` are then
    the child's (``ProjectPaths.with_initiative``), whose store is judged on its
    own here, first — each child folder can have its own topology — and the
    parent is recorded on the run and armed on its run-end sweep. Unset, the store
    was judged by the caller and is not judged again.

    ``plugin_grants`` is what a caller that already ran :func:`_launch_gates` got
    from them (``run`` on a parent, ahead of its start close): the gates are not
    run again and those grants are used. None runs the gates here."""
    tickets = source == worksource.SOURCE_TICKETS
    if (
        parent_initiative is not None
        and (rc := _reject_store_topology(project, pol, source, initiative=paths.active_initiative))
        is not None
    ):
        return rc

    if plugin_grants is None:
        gated = _launch_gates(project, paths, pol, source)
        if isinstance(gated, int):
            return gated
        plugin_grants = gated

    # The launch baseline for the auto-sweep child's config re-read (#461 point 4).
    # Taken ONCE, from the same `pol` the engine is about to freeze, and used for
    # both the factory's gate and the RunState stamp so the two cannot disagree.
    #
    # `profiles` is resolved once here for the same reason and carried into
    # compose_run: the digest and `make_adapters` each used to read
    # profiles/*.toml separately, so the stamped baseline could describe bytes
    # this run never launched — and every later auto-sweep is held to that
    # baseline. See `_launch_profiles` for why this is an over-refusal fix and
    # not the child gate's check-then-use.
    profiles = _launch_profiles(pol, project)
    trusted_digest = _trusted_config_digest(pol, project, profiles=profiles)

    # The composition (run dir + state + pid + adapters + engine) lives in
    # runsetup; cmd_run stays parse -> compose -> render. Engine/StoriesEngine and
    # _make_adapters are handed in from this module's namespace so the test suite's
    # `monkeypatch.setattr(cli, "Engine"/"_make_adapters", ...)` still applies.
    composed = runsetup.compose_run(
        project=project,
        paths=paths,
        policy=pol,
        run_id=args.run_id,
        # a tickets run's selectors are resolved: an epic slug and a ticket ref
        epic_filter=None if tickets else args.epic,
        story_filter=(scope.ref or None) if tickets else args.story,
        ticket_epic_filter=scope.epic,
        max_stories=args.max_stories,
        source=source,
        spec_folder=spec_folder,
        # a chained child's run-end sweep works the child's ledger and pins the parent
        sweep_factory=_sweep_factory(
            project,
            paths,
            trusted_digest,
            plugin_grants=plugin_grants,
            parent_initiative=parent_initiative,
        ),
        make_adapters=_make_adapters,
        engine_cls=Engine,
        stories_engine_cls=StoriesEngine,
        tickets_engine_cls=TicketsEngine,
        trusted_config_digest=trusted_digest,
        profiles=profiles,
        plugin_grants=plugin_grants,
        parent_initiative=parent_initiative,
    )
    launched_roles = worksource.launch_roles(source, pol.gates.retrospective)
    _warn_bypass_dropped(pol, project, launched_roles, profiles=profiles, journal=composed.journal)
    _warn_hook_relay_unregistered(
        pol, paths.project, launched_roles, profiles=profiles, journal=composed.journal
    )
    print(f"run {composed.run_id} starting (attach: bmad-loop attach)")
    return composed


def _launch_gates(
    project: Path, paths: bmadconfig.ProjectPaths, pol, source: str, *, worker: bool = False
) -> GrantSet | int:
    """The launch gates no child initiative changes, in order: the worktree-clean
    check, the plugin grants read, the skills preflight, the stale reconcile and
    plugin trust. Each reads ``paths.repo_root``/``paths.project`` alone, which
    ``ProjectPaths.with_initiative`` keeps, so a parent's paths and its child's
    answer alike. Returns the grants, or an rc to abort with.

    #496/#497: the plugin grants are read ONCE, here, and refused against before
    the run dir exists; the same frozen set reaches the skills preflight, the
    engine's registry build and the auto-sweep factory's closure, so no later
    layer reads the store.

    ``worker`` (a parallel fan-out worker run, `workerrun`) skips the
    worktree-clean check and the stale reconcile: the coordinator owns the main
    checkout, which its integration lane may be writing, and a reconcile at worker
    start would sweep sibling worker runs. The plugin grants, the skills preflight
    and plugin trust still run."""
    traits = worksource.traits_for(source)
    if not worker and not verify.worktree_clean(paths.repo_root, project=paths.project):
        print("git worktree is not clean — commit or stash first", file=sys.stderr)
        return 1

    plugin_grants = _launch_plugin_grants(project)
    if not _require_base_skills(
        paths.project,
        pol,
        paths.repo_root,
        plugin_grants,
        workspace_root=paths.workspace_root,
        require_stories=traits.stories_primitive,
        require_tickets=source == worksource.SOURCE_TICKETS,
    ):
        return 1

    if not worker:
        _reconcile_stale(project, paths, pol)

    if (rc := _reject_plugin_trust(paths, pol, plugin_grants)) is not None:
        return rc
    return plugin_grants


def _chain_parent(paths: bmadconfig.ProjectPaths) -> str | int | None:
    """The active initiative when it is a parent initiative — its ``tickets.toml``
    lists ``[[initiative]]`` children, read as the tickets preflight reads it
    (``install._initiative_children``) — else None; exit 1 when the read faults."""
    folder = paths.initiative_folder
    if paths.era != "v7" or folder is None or not paths.active_initiative:
        return None
    children, breakdown, fault = install._initiative_children(folder)
    if fault:
        print(f"tickets mode: cannot read {breakdown}: {fault}", file=sys.stderr)
        return 1
    return None if children is None else paths.active_initiative


def _chain_selector_refusal(parent: str) -> str:
    """Why ``run`` (and its dry run) refuses ``--epic``/``--story`` on the parent
    initiative ``parent``."""
    return (
        f"error: initiative {parent!r} is a parent initiative: --epic and --story "
        "select within one initiative — set `[core] active_initiative` to the "
        "child to scope a run"
    )


def _chain_ticket_tree(
    project: Path, parent: str, folder: Path | None = None
) -> tickettree.TicketTree:
    """A main-checkout tree pinned to the parent initiative ``parent`` (the live
    ``[core] active_initiative``), reading through a child's ``folder`` when given."""
    return tickettree.TicketTree(
        multirepo.documents_root(project), pinned_initiative=parent, folder=folder
    )


def _fresh_pick(
    next_view: ticketmodel.NextView,
    status_view: ticketmodel.StatusView,
    scope: tickets_source.PickScope = tickets_source.EVERYTHING,
) -> tickets_source.PickDecision:
    """The pick a fresh tickets run makes first: no ticket touched, no closure,
    approval or acknowledgement recorded. The dry run previews it; the initiative
    chain reads a ``Skip`` as a child with nothing left to dispatch."""
    return tickets_source.decide_pick(next_view, status_view, {}, {}, (), scope)


def _chain_pick(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    parent: str,
    view: ticketmodel.ParentView | None = None,
    *,
    after_close: bool = False,
) -> initiativechain.ChildPick:
    """The next child of the parent initiative ``parent`` (``paths`` are the
    parent's): :func:`initiativechain.next_child` over ``next <parent>`` (``view``
    when the caller already read it), passing over as ``drained`` a ready child
    whose fresh pick (:func:`_fresh_pick`) finds nothing to dispatch. Reads only.
    ``after_close`` (the dry run) re-judges the pick as if
    :func:`_close_drained_children` had closed each drained child whose fresh pick
    finds nothing (:func:`initiativechain.next_child_after_close`). Raises
    :class:`tickettree.TicketsError` on a tree fault and ValueError on a child
    slug that is no folder name."""
    folder = paths.initiative_folder
    assert folder is not None  # _chain_parent
    if view is None:
        view = _chain_ticket_tree(project, parent).parent_next(folder)
    empty: dict[str, bool] = {}

    def nothing_left(child: ticketmodel.ChildInitiative) -> bool:
        if child.slug not in empty:
            tree = _chain_ticket_tree(
                project, parent, paths.with_initiative(child.slug).initiative_folder
            )
            decision = _fresh_pick(tree.next(), tree.status())
            empty[child.slug] = isinstance(decision, tickets_source.Skip)
        return empty[child.slug]

    def drained(child: ticketmodel.ChildInitiative) -> str | None:
        return initiativechain.DRAINED if nothing_left(child) else None

    if after_close:
        return initiativechain.next_child_after_close(view, drained, nothing_left)
    return initiativechain.next_child(view, drained)


def _passed_over_note(pick: initiativechain.ChildPick) -> str:
    """`` (passed over: a (drained), b (no-folder))``, or ``""``."""
    if not pick.passed_over:
        return ""
    return " (passed over: " + ", ".join(f"{p.slug} ({p.why})" for p in pick.passed_over) + ")"


def _waiting_note(pick: initiativechain.ChildPick) -> str:
    """`` — waiting: b on a (in-progress); c on a (in-progress), d (no-folder)``:
    each waiting child and the prerequisites it waits on, with their status; or
    ``""``."""
    if not pick.waiting:
        return ""
    parts: list[str] = []
    for slug in pick.waiting:
        on = [f"{w.prerequisite} ({w.status})" for w in pick.waiting_on if w.slug == slug]
        parts.append(f"{slug} on {', '.join(on)}" if on else slug)
    return " — waiting: " + "; ".join(parts)


def _chain_end_line(parent: str, end: str, pick: initiativechain.ChildPick | None) -> str:
    """The human line for a chain that ends: why, what still waits and on what,
    what was passed over."""
    line = f"initiative chain {parent}: ends ({end})"
    return line + ("" if pick is None else _waiting_note(pick) + _passed_over_note(pick))


def _journal_chain_end(
    journal: Journal,
    parent: str,
    end: str,
    pick: initiativechain.ChildPick | None = None,
    error: str | None = None,
) -> None:
    """``initiative-chain-end`` in the finished run's journal. ``end`` is a
    :data:`initiativechain.ChainEnd`, ``stalled``, ``stop-requested``,
    ``max-stories``, ``store-commit-failed``, ``launch-refused`` or ``fault``.
    Each prerequisite a
    waiting child waits on is one row of three parallel lists: the child
    (``waiting_child``), the prerequisite (``waiting_on``) and its status
    (``waiting_on_status``, :func:`initiativechain.prerequisite_status`)."""
    extras = {} if error is None else {"error": error}
    waits = () if pick is None else pick.waiting_on
    journal.append(
        "initiative-chain-end",
        parent=parent,
        end=end,
        waiting=[] if pick is None else list(pick.waiting),
        waiting_child=[w.slug for w in waits],
        waiting_on=[w.prerequisite for w in waits],
        waiting_on_status=[w.status for w in waits],
        passed_over=[] if pick is None else [p.slug for p in pick.passed_over],
        passed_over_why=[] if pick is None else [p.why for p in pick.passed_over],
        **extras,
    )


def _chain_end(
    finished: runsetup.ComposedRun,
    parent: str,
    end: str,
    pick: initiativechain.ChildPick | None = None,
    *,
    error: str | None = None,
) -> int:
    """End the chain after ``finished``: journal it there, print why, and return
    the rc (0 for an orderly end, 1 for a fault)."""
    _journal_chain_end(finished.journal, parent, end, pick, error)
    if error is None:
        print(_chain_end_line(parent, end, pick))
        return 0
    print(f"initiative chain {parent}: ends ({end}): {error}", file=sys.stderr)
    return 1


def _chain_stop_requested(finished: runsetup.ComposedRun) -> bool:
    """Whether a stop was asked of the finished run: a request still lodged
    (``runs.graceful_stop_requested``, what ``bmad-loop stop`` writes), or one the
    engine discarded because the run had nothing left to stop
    (``stop-request-discarded``) since it last started — fresh, or resumed
    (``run-resume``), so the request was made while it built and was meant for
    the chain. A discard before the last resume was a request the operator's
    resume overrode (the engine discards one pending when it pauses, too)."""
    if runs.graceful_stop_requested(finished.run_dir):
        return True
    entries = finished.journal.entries()
    since = max((i for i, e in enumerate(entries) if e.get("kind") == "run-resume"), default=-1)
    return any(e.get("kind") == "stop-request-discarded" for e in entries[since + 1 :])


def _landed_a_ticket(state: RunState) -> bool:
    """Whether the run landed at least one ticket (a unit DONE or AWAITING_OPERATOR)."""
    landed = (Phase.DONE, Phase.AWAITING_OPERATOR)
    return any(task.phase in landed for task in state.tasks.values())


class _ChainStartLog(Journal):
    """Where the closes before a chain's first run journal: no run dir exists yet
    (the start pick journals nothing either), so the rows are kept in memory, while
    each close and skip is printed — the :class:`_ConfirmMarkLog` shape. Once the
    first child's run is composed, :meth:`replay` appends them, in order, to its
    journal; a start that composes no run (no child to pick, a close that could
    not be committed, a refused launch) leaves them printed only."""

    def __init__(self) -> None:  # no run dir: nothing is written
        self.rows: list[dict[str, object]] = []

    def append(self, kind: str, **fields: Any) -> None:
        self.rows.append({"kind": kind, **fields})

    def replay(self, journal: Journal) -> None:
        """Append every kept row to ``journal``, in order, with its fields as kept."""
        for row in self.rows:
            fields = dict(row)
            kind = fields.pop("kind")
            journal.append(str(kind), **fields)


def _child_runs_holding(project: Path) -> tuple[dict[str, tuple[str, str, str]], str | None]:
    """The child initiatives a recorded run of ``project`` still holds, as ``{slug:
    (why, run_id, status)}`` with the first such run (oldest first), and what of
    the runs dir could not be read, or None.

    A run holds its initiative while it is not finished: ``run-live`` when its
    engine is running or may be (``runs.RUNNING``, ``runs.UNKNOWN``), else
    ``run-unfinished`` — a paused, stopped, crashed or interrupted run, which a
    resume drives on (and a chained one's resume closes its child itself). A sweep
    holds its initiative only while live: it works the child's ledger, writes no
    ticket or initiative status, and its resume does not go on with the chain. A
    parallel worker run (``worker_of``) carries its coordinator's initiative and
    defers to it while the coordinator is listed: it holds only while live, and the
    coordinator's own entry holds the child while the coordinator is unfinished, so
    a stopped worker left behind a finished coordinator holds nothing. An orphan
    worker, whose coordinator is not listed, holds by its own status. A run whose
    state cannot be read joins the fault: it may hold any child."""
    infos, fault = runs.discover_runs(project)
    faults = [] if fault is None else [fault]
    listed = {info.run_id for info in infos}
    held: dict[str, tuple[str, str, str]] = {}
    for info in infos:
        if info.status == runs.FINISHED:
            continue
        live = info.status in (runs.RUNNING, runs.UNKNOWN)
        if info.run_type == "sweep" and not live:
            continue
        try:
            state = load_state(info.run_dir)
        except (OSError, ValueError, KeyError, TypeError) as e:
            faults.append(f"run {info.run_id}: cannot read its state ({type(e).__name__}: {e})")
            continue
        if info.worker_of in listed and info.worker_of != info.run_id and not live:
            continue
        if state.initiative and state.initiative not in held:
            why = "run-live" if live else "run-unfinished"
            held[state.initiative] = (why, info.run_id, info.status)
    return held, "; ".join(faults) or None


# How long the chain driver waits for a finished child run's worker runs to exit
# before it closes the child, and how often it looks again (`_await_child_workers`).
_CHAIN_WORKER_WAIT_S = 60.0
_CHAIN_WORKER_TICK_S = 1.0
_chain_sleep = time.sleep  # a test seam, beside `_chain_clock`
_chain_clock = time.monotonic  # a test seam


def _await_child_workers(project: Path, finished: RunState) -> str | None:
    """Before the chain driver closes the child the run ``finished`` built, wait
    for that run's parallel worker runs (``worker_of`` naming it) to exit, so
    ``TicketTree.mark_initiative_done`` never runs while one is live.

    Returns why the chain cannot go on, or None. A finished run that still holds
    parallel units not landed (`coordinator.unsettled_parallel_units`) is a
    fault: a coordinator finishes only once nothing is in flight and its
    integration lane is empty, so nothing is waited on and nothing is closed.
    Otherwise, while a worker run reads live (``runs.RUNNING`` or
    ``runs.UNKNOWN``), one waiting line is printed and the driver sleeps
    ``_CHAIN_WORKER_TICK_S`` at a time, up to ``_CHAIN_WORKER_WAIT_S``. A wait
    that times out is printed and returns None: the close then skips the child
    as ``run-live`` (:func:`_child_runs_holding`, journaled) while one is still
    live, so it stays open.
    A runs dir that cannot be read is not waited on either; the close reports it
    as ``runs-unread``."""
    units = unsettled_parallel_units(finished.workers, finished.integration_queue)
    if units:
        return (
            f"run {finished.run_id} finished with parallel units not landed: "
            f"{', '.join(units)}; only a coordinator lands them, so "
            f"{finished.initiative} is not closed"
        )
    parent = finished.parent_initiative
    deadline = _chain_clock() + _CHAIN_WORKER_WAIT_S
    waited = False
    while live := [
        info.run_id
        for info in runs.discover_runs(project)[0]
        if info.worker_of == finished.run_id and info.status in (runs.RUNNING, runs.UNKNOWN)
    ]:
        if not waited:
            print(
                f"initiative chain {parent}: waiting for worker run(s) {', '.join(live)} "
                f"of run {finished.run_id} to exit"
            )
            waited = True
        if _chain_clock() >= deadline:
            print(
                f"initiative chain {parent}: stopped waiting for worker run(s) "
                f"{', '.join(live)} of run {finished.run_id} after "
                f"{_CHAIN_WORKER_WAIT_S:g}s; {finished.initiative} is not closed while one is live"
            )
            return None
        _chain_sleep(_CHAIN_WORKER_TICK_S)
    return None


def _child_store(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    pol,
    slug: str,
    built: RunState | None,
) -> ticketstore.StoreTopology | str | None:
    """The store topology a close of child ``slug`` commits in: the one the run
    ``built`` recorded when it built ``slug``, else ``slug``'s store classified now
    (``ticketstore.assess_store``, as a chained launch judges it). None when there
    is nothing to classify; the refusal message for a store tickets runs refuse."""
    if built is not None and built.initiative == slug:
        recorded = runs.live_store_topology(built, project)
        return ticketstore.StoreTopology.from_dict(recorded) if recorded else None
    result = ticketstore.assess_store(paths.with_initiative(slug), pol.unit_isolation, chained=True)
    if isinstance(result, ticketstore.StoreRefusal):
        return ticketstore.store_topology_conflict(result) or result.code
    return result


def _close_drained_children(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    pol,
    parent: str,
    journal: Journal,
    built: RunState | None = None,
) -> str | None:
    """Mark every child of the parent initiative ``parent`` that ``next <parent>``
    reads drained (``initiativechain.drained``) ``status: done``, so its
    dependents become ready before the chain picks (``paths`` are the parent's).
    ``built`` is the finished child run the driver closes after, or None before a
    chain's first run.

    Each close goes through ``TicketTree.mark_initiative_done`` on a main-checkout
    tree pinned to ``parent``, journaled into ``journal``; then the file is
    committed where its store is versioned (the code repo for T1, the store's own
    repo for T3/T4), through ``ticketstore.StoreCommitter`` and journaled as the
    engine's store commits are. A drained child is left open, journaled as
    ``initiative-close-skipped`` (``parent``, ``slug``, ``why``, ``blocking_run``,
    ``detail``) and printed, when:

    * ``run-live`` / ``run-unfinished``: a recorded run still holds it
      (:func:`_child_runs_holding`), or ``runs-unread``: the runs dir could not be
      read whole, so one may;
    * ``work-left``: it is not the child ``built`` built and its fresh pick
      (:func:`_fresh_pick`) still finds work — an epic awaiting closure or not yet
      broken down, which a run of the child does; a finished run vouches for its
      own child;
    * ``store-refused``: its store is one tickets runs refuse;
    * ``uncommitted-edit``: its store is versioned and the child's file holds a
      change git reports (``verify.path_clean``). The close commits the whole
      file, so it would carry a person's edit in progress into its bookkeeping
      commit.

    Returns None, or why the chain cannot go on: a close that could not be
    committed (``store-commit-failed`` / ``store-commit-foreign-dirt`` journaled).
    Tree faults raise."""
    parent_folder = paths.initiative_folder
    assert parent_folder is not None  # _chain_parent
    tree = _chain_ticket_tree(project, parent)
    drained = [c for c in tree.parent_next(parent_folder).initiatives if initiativechain.drained(c)]
    if not drained:
        return None
    held, fault = _child_runs_holding(project)
    label = built.run_id if built is not None else f"chain {parent}"
    for child in drained:
        slug = child.slug
        skip: tuple[str, str, str] | None = None
        if fault is not None:
            skip = ("runs-unread", "", fault)
        elif slug in held:
            why, run_id, status = held[slug]
            skip = (why, run_id, f"run {run_id} is {status}")
        elif built is None or built.initiative != slug:
            child_tree = _chain_ticket_tree(
                project, parent, paths.with_initiative(slug).initiative_folder
            )
            decision = _fresh_pick(child_tree.next(), child_tree.status())
            if not isinstance(decision, tickets_source.Skip):
                skip = ("work-left", "", "its first pick still finds work")
        topology = None
        if skip is None:
            store = _child_store(project, paths, pol, slug, built)
            if isinstance(store, str):
                skip = ("store-refused", "", store)
            else:
                topology = store
                edited = _child_file_edited(paths, parent_folder, slug, topology)
                if edited is not None:
                    skip = ("uncommitted-edit", "", edited)
        if skip is not None:
            why, run_id, detail = skip
            journal.append(
                "initiative-close-skipped",
                parent=parent,
                slug=slug,
                why=why,
                blocking_run=run_id,
                detail=detail,
            )
            print(f"initiative chain {parent}: leaves {slug} open ({why}: {detail})")
            continue
        mark = tree.mark_initiative_done(parent_folder, slug, journal=journal)
        if mark.outcome != "written":
            continue
        print(f"initiative chain {parent}: closed {slug} (drained)")
        if topology is None or topology.versioning == "none":
            continue
        repo = topology.store_repo if topology.store_repo is not None else paths.repo_root
        committer = ticketstore.StoreCommitter(repo, paths.repo_root)
        message = f"chore(tickets): {slug} done [bmad-loop {label}]"
        try:
            result = committer.commit(slug, [mark.file], message)
        except ticketstore.StoreCommitError as e:
            journal.append("store-commit-failed", story_key=slug, error=str(e))
            return f"closing {slug} could not be committed: {e}"
        if result.foreign:
            journal.append("store-commit-foreign-dirt", story_key=slug, count=len(result.foreign))
            return (
                f"closing {slug} could not be committed: {len(result.foreign)} path(s) "
                "hold changes staged by someone else"
            )
        journal.append("store-committed", story_key=slug, commit=result.sha)
    return None


def _child_file_edited(
    paths: bmadconfig.ProjectPaths,
    parent_folder: Path,
    slug: str,
    topology: ticketstore.StoreTopology | None,
) -> str | None:
    """Why closing child ``slug`` would commit a change the chain does not own:
    its file ``<parent_folder>/../<slug>/<slug>.md`` (the one
    ``TicketTree.mark_initiative_done`` writes) differs from HEAD in the repo
    its close commits in, or None. An unversioned store commits nothing, and a
    file outside that repo is one ``StoreCommitter`` does not stage."""
    if topology is None or topology.versioning == "none":
        return None
    repo = topology.store_repo if topology.store_repo is not None else paths.repo_root
    file = parent_folder.parent / slug / f"{slug}.md"
    try:
        rel = file.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        return None
    if verify.path_clean(repo, rel):
        return None
    return f"{rel} has uncommitted changes in {repo} — commit or stash them"


def _chain_budget(state: RunState) -> int | None:
    """What is left of the chain's ``--max-stories`` after the child run ``state``:
    its own cap (the budget left when it launched) less the units it dispatched,
    counted as the engine counts against the cap (``Engine._dispatched_count``:
    every task the run recorded). None when the chain has no cap."""
    if state.max_stories is None:
        return None
    return state.max_stories - len(state.tasks)


def _drive_initiative_chain(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    pol,
    finished: runsetup.ComposedRun,
) -> int:
    """Build a parent initiative's children one run after another, after the run
    ``finished`` — launched by ``run`` or driven by a resume of a recorded run
    (``resume``, ``resolve``, and the TUI gestures that spawn them). ``paths`` are
    the parent's, as the caller loaded them; ``pol`` is the policy it loaded.
    Goes on only while the run just built finished (``RunState.finished``: not
    paused, escalated, stopped or crashed), is a chained child run
    (``parent_initiative`` set, and not a sweep: a chained child's run-end sweep
    carries the parent too) and replays nothing (``replay_of`` empty); otherwise
    returns 0 at once.

    Per switch, in order: a stop asked of the finished run ends the chain
    (:func:`_chain_stop_requested`); the finished run's parallel worker runs (a
    chained child run fans its tickets out under ``[scm] max_parallel > 1``) are
    waited on, up to ``_CHAIN_WORKER_WAIT_S``, after which the driver goes on and
    the close skips the child as ``run-live`` while one is still live, and
    parallel units it did not land end the chain as ``fault``
    (:func:`_await_child_workers`); every drained child — the
    one just built, and any other a stopped chain or a hand left open — is marked
    done (:func:`_close_drained_children`, which ``run`` also calls before its
    first pick) so its dependents become ready; the next child is picked
    (:func:`_chain_pick`); a spent ``--max-stories`` budget
    (:func:`_chain_budget`) ends the chain as ``max-stories``; picking the child
    just built again when its run landed no ticket ends it as ``stalled``, since
    another run would do the same. The finished run's journal gets
    ``initiative-chain-next`` (``parent``, ``from_child``, ``to_child``, the
    passed-over slugs and why) or ``initiative-chain-end`` (``parent``, ``end``,
    the waiting slugs and what each waits on); the next run, once composed,
    ``initiative-chain`` (``parent``, ``previous_run``, ``previous_child``). One
    line per switch is printed. A next launch a gate refuses (a dirty tree, the
    skills, plugin trust, the child's store) leaves ``initiative-chain-next``
    followed by ``initiative-chain-end`` ``launch-refused`` (the pick, and an
    ``error`` naming the child and the rc), so the journal shows no switch to a
    child that never got a run.

    Each next run launches with no ``--run-id`` (it mints its own; ``run``'s names
    the first child's run alone), the budget left as its ``--max-stories``, and
    the finished run's spec folder. It runs in this process, so in the control
    window the TUI opened for the first run, named for that run: once composed,
    the next run renames that window for itself and claims it
    (``_claim_ctl_window`` with ``renamed``), so the TUI's attach and stop on the
    next run reach the window and those on the finished run no longer do. A
    claim that does not land is printed and journaled ``ctl-window-claim-failed``
    in the next run, which goes on regardless. The claim's ``launched`` is
    ``_ctl_minted``, this process's own ``--ctl-launch``, whichever command
    started the chain: a launched ``run`` sets no ``_ctl_launch``, so a session
    probe gone unanswered at its switch is reported as a launched resume's is
    (#925), while an operator's shell still claims nothing in silence.

    Returns 0, 1 for a tree fault, parallel units not landed or a close that
    could not be committed, or the refusal rc of the next launch."""
    while True:
        state = finished.state
        parent = state.parent_initiative
        if (
            parent is None
            or state.run_type == "sweep"
            or state.replay_of
            or state.worker_of
            or not state.finished
        ):
            if parent is not None and not state.finished:
                print(
                    f"initiative chain {parent}: stops at {state.initiative} — run "
                    f"{state.run_id} did not finish"
                )
            return 0
        if _chain_stop_requested(finished):
            return _chain_end(finished, parent, "stop-requested")
        if (stranded := _await_child_workers(project, state)) is not None:
            return _chain_end(finished, parent, "fault", error=stranded)
        try:
            owed = _close_drained_children(project, paths, pol, parent, finished.journal, state)
            if owed is not None:
                return _chain_end(
                    finished,
                    parent,
                    "store-commit-failed",
                    error=f"{owed} (see the journal of run {state.run_id}) — commit it, "
                    "then run again",
                )
            pick = _chain_pick(project, paths, parent)
        except (tickettree.TicketsError, ValueError, bmadconfig.BmadConfigError) as e:
            return _chain_end(finished, parent, "fault", error=str(e))
        if pick.child is None:
            return _chain_end(finished, parent, pick.end or "", pick)
        budget = _chain_budget(state)
        if budget is not None and budget <= 0:
            return _chain_end(finished, parent, "max-stories", pick)
        child = pick.child.slug
        if child == state.initiative and not _landed_a_ticket(state):
            return _chain_end(finished, parent, "stalled", pick)
        finished.journal.append(
            "initiative-chain-next",
            parent=parent,
            from_child=state.initiative,
            to_child=child,
            passed_over=[p.slug for p in pick.passed_over],
            passed_over_why=[p.why for p in pick.passed_over],
        )
        print(f"initiative chain {parent}: {state.initiative} -> {child}{_passed_over_note(pick)}")
        launched = _launch_run(
            project,
            paths.with_initiative(child),
            pol,
            argparse.Namespace(run_id=None, epic=None, story=None, max_stories=budget),
            source=worksource.SOURCE_TICKETS,
            spec_folder=state.spec_folder,
            scope=tickets_source.EVERYTHING,
            parent_initiative=parent,
        )
        if isinstance(launched, int):
            _journal_chain_end(
                finished.journal,
                parent,
                "launch-refused",
                pick,
                f"the launch of {child} was refused (exit {launched})",
            )
            print(
                f"initiative chain {parent}: ends (launch-refused): the launch of {child} "
                "was refused",
                file=sys.stderr,
            )
            return launched
        launched.journal.append(
            "initiative-chain",
            parent=parent,
            previous_run=state.run_id,
            previous_child=state.initiative,
        )
        # Under the run's state lock, as every claim is: the record's writers
        # and cleanup's removal of the run serialize on it. The claim's other
        # precondition, no live engine but this one, holds by construction:
        # compose_run published this process's pid under the same lock, so no
        # rival resume can accept the new run.
        try:
            with state_lock(launched.run_dir):
                _claim_ctl_window(
                    project,
                    launched.run_dir,
                    launched.state,
                    renamed=True,
                    launched=_ctl_minted,
                )
        except OSError as exc:
            _report_ctl_window_fault(
                launched.run_dir,
                f"could not lock run {launched.run_id} to claim this window as its "
                f"control window: {exc}",
                launched.state,
            )
        print(launched.engine.run().render())
        finished = launched


def _render_invocation(pol, project: Path, role: str, prompt: str) -> str:
    from .adapters import registry as adapter_registry
    from .adapters.profile import ProfileError, get_profile

    cfg = pol.adapter.resolved(role)
    profile = get_profile(cfg.name, project)
    # The profile `make_adapters` launches: resolved for the role's
    # permission_mode, refused in the same words when the profile has no mapping.
    try:
        profile = profile.for_permission_mode(cfg.permission_mode)
    except ProfileError as e:
        raise SystemExit(f"error: adapter {role} session: {e}") from e
    # Keyed on the adapter KIND, not on `hookless`: the registry decoupled the two
    # axes, so an `opencode-http` profile carrying a hook dialect still launches
    # the HTTP adapter (and sends effort), while a hookless profile of another
    # kind never does. The preview must follow the adapter `make_adapters` builds.
    if profile.adapter == adapter_registry.OPENCODE_HTTP:
        # HTTP/SSE transport — there is no shell invocation to print. Render
        # the real sequence (per-session server spawn + API prompt) instead of
        # a fake argv that run would never execute.
        model = f" model={cfg.model}" if cfg.model else ""
        # effort is sent as the model `variant` (#643: per prompt on 1.x, on the
        # session's model ref on 2.x); shown under the policy's own key so the
        # preview distinguishes the configurations. Protocol-neutral: the server
        # API major is detected from `--version` at spawn, which a preview never
        # runs.
        effort = f" effort={cfg.effort}" if cfg.effort else ""
        # launch_args sits between binary and `serve`, as `_serve_argv` builds it.
        launcher = " ".join((profile.binary, *profile.launch_args))
        return (
            f"{launcher} serve --hostname 127.0.0.1 --port <auto> "
            f'(cwd=<worktree>) → create session → prompt "{profile.render_prompt(prompt)}"'
            f"{model}{effort}"
        )
    extra = cfg.extra_args if cfg.extra_args is not None else profile.bypass_args
    argv = [
        profile.binary,
        *profile.launch_args,
        f'"{profile.render_prompt(prompt)}"',
        # Shell-quoted like `build_command` launches them, so a token carrying
        # spaces or JSON (a sandboxed mode's `--settings {...}`) previews as the
        # one argument it is; plain flags print unchanged.
        *(shlex.quote(a) for a in extra),
    ]
    if cfg.model:
        argv += [profile.model_flag, cfg.model]
    # The launch mints a fresh UUID4 per session (DW-505) and appends it last,
    # as `build_command` does; a preview has none, so it shows the placeholder.
    if profile.session_id_flag:
        argv += [profile.session_id_flag, "<auto>"]
    return " ".join(argv)


def _events_dir_preview(project: Path) -> str | None:
    """``BMAD_LOOP_EVENTS_DIR`` as a real run would set it, with a ``<run-id>``
    placeholder standing in for the id no dry run has (a preview creates nothing,
    so the placeholder never reaches a filesystem). Printed once per preview
    rather than on every story's ``env:`` line: only the run id varies, and the
    path is long.

    ``None`` — plus the state root's own error on stderr — when no state root can
    be resolved. A real run resolves the same path while building its adapters, so
    silently dropping the line would turn a preview into a promise the run cannot
    keep."""
    try:
        return str(runs.events_dir_for(project, "<run-id>"))
    except runs.StateRootError as e:
        print(f"warning: {e}", file=sys.stderr)
        return None


def _dry_run(
    paths: bmadconfig.ProjectPaths,
    pol,
    args: argparse.Namespace,
    source: str = worksource.SOURCE_SPRINT,
    spec_folder: str = "",
) -> int:
    """``run --dry-run``: print what ``source``'s queue would dispatch, spawning
    nothing — one printer per work source in ``_DRY_RUNNERS``."""
    return _DRY_RUNNERS[source](paths, pol, args, spec_folder)


def _dry_run_sprint(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int:
    """Print the sprint-status queue ``run`` would process, one story per block."""
    _warn_preflight_would_abort(paths, pol)
    _warn_bypass_dropped(pol, paths.config_root, _sprint_launch_roles(pol))

    def render(role: str, prompt: str) -> str:
        return _render_invocation(pol, paths.config_root, role, prompt)

    ss = sprintstatus.load(paths.sprint_status)
    _warn_unknown_keys(ss)
    try:
        queue = sprintstatus.select_actionable(ss, args.epic, args.story)
    except sprintstatus.SprintStatusError as e:
        print(e, file=sys.stderr)
        return 1
    if args.max_stories is not None:
        queue = queue[: args.max_stories]
    if not queue:
        print("no actionable stories")
        return 0
    print(f"would process {len(queue)} stories (gates={pol.gates.mode}):")
    if (events_dir := _events_dir_preview(paths.project)) is not None:
        print(f"  env (every session): BMAD_LOOP_EVENTS_DIR={events_dir}")
    dev_skill = _dev_skill_for_role(pol, paths, "dev")
    review_skill = _dev_skill_for_role(pol, paths, "review")
    for story in queue:
        print(f"\n  {story.key} (epic {story.epic}, status {story.status})")
        print(f"    dev:    {render('dev', f'/{dev_skill} {story.key}')}")
        print(f"    review: {render('review', f'/{review_skill} <done spec from dev>')}")
        print(f"    env:    BMAD_LOOP_MODE=1 BMAD_LOOP_STORY_KEY={story.key}")
    return 0


def _checkpoint_badge(row: stories_mod.StoryRow) -> str:
    """`` [spec-checkpoint, done-checkpoint]`` for a story's HITL flags, or ``""``
    when it sets neither. Shared spelling for the dry-run schedule + status."""
    marks = []
    if row.spec_checkpoint:
        marks.append("spec-checkpoint")
    if row.done_checkpoint:
        marks.append("done-checkpoint")
    return f" [{', '.join(marks)}]" if marks else ""


def _dry_run_stories(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int:
    """Print the linear stories-mode schedule (list order, checkpoints, live
    on-disk state) — no topo waves, one story per line, spawns nothing."""
    _warn_preflight_would_abort(paths, pol, require_stories=True)
    _warn_bypass_dropped(pol, paths.config_root, ("dev", "review"))
    folder = stories_mod.resolve_spec_folder(paths.project, spec_folder)
    # The real dispatch always uses the project-relative folder (the engine
    # relativizes it); render the identical string here so dry-run and run agree —
    # including the refusal, which is the one answer `run` would not survive. No
    # `(spec folder: ...)` suffix like the sibling below: the reason already names
    # the spec folder and the project root, and on this leg `folder` is only
    # `spec_folder` re-spelled (the raise is reachable from the absolute branch
    # alone), so the suffix would print the same path a third time.
    try:
        rel = stories_mod.relativize_spec_folder(paths.project, spec_folder)
    except stories_mod.StoriesError as e:
        print(f"stories mode: {e}", file=sys.stderr)
        return 1
    try:
        rows = stories_mod.story_rows(folder, selector=args.story, max_stories=args.max_stories)
    except stories_mod.StoriesError as e:
        print(f"stories mode: {e} (spec folder: {folder})", file=sys.stderr)
        return 1
    if args.story and not rows:
        print(f"stories mode: story id {args.story!r} not found in stories.yaml", file=sys.stderr)
        return 1
    spec_ok = "" if (folder / "SPEC.md").is_file() else "  [!] SPEC.md missing"
    print(
        f"stories mode: {len(rows)} stories from {folder}/stories.yaml "
        f"(gates={pol.gates.mode}){spec_ok}"
    )
    if (events_dir := _events_dir_preview(paths.project)) is not None:
        print(f"  env (every session): BMAD_LOOP_EVENTS_DIR={events_dir}")
    print("linear schedule (list order — no depends_on, strictly serial):")
    dev_skill = _dev_skill_for_role(pol, paths, "dev")
    for row in rows:
        print(f"\n  {row.position}. {row.id}  ({row.label}){_checkpoint_badge(row)}  {row.title}")
        # A spec_checkpoint story whose plan is not yet on disk dispatches leg 1
        # (Halt after planning + BMAD_LOOP_PLAN_HALT); mirror the real dispatch's
        # markers so dry-run does not under-report what run would emit.
        plan_halt = stories_mod.is_plan_halt_leg(row.spec_checkpoint, row.state)
        dispatch = f"/{dev_skill} Spec folder: {rel}. Story id: {row.id}."
        if plan_halt:
            dispatch += " Halt after planning."
        print(f"    dev:    {_render_invocation(pol, paths.config_root, 'dev', dispatch)}")
        env = f"BMAD_LOOP_MODE=1 BMAD_LOOP_STORY_KEY={row.id} BMAD_LOOP_SPEC_FOLDER={rel}"
        if plan_halt:
            env += " BMAD_LOOP_PLAN_HALT=1"
        print(f"    env:    {env}")
    return 0


def _epic_selector(text: str) -> int | str:
    """``run --epic``'s argparse type: an int whenever ``int()`` reads one (sprint
    mode's epic number, unchanged), else the text — an epic id, slug or
    ``epic-<slug>`` that only tickets mode accepts (``cmd_run`` refuses it with
    ``ExitCode.USAGE`` elsewhere)."""
    try:
        return int(text)
    except ValueError:
        return text


class _TicketSelectorError(Exception):
    """A ``--epic``/``--story`` selector that names no ticket a tickets run can start."""


def _ticket_epic_slug(status_view: ticketmodel.StatusView, selector: int | str) -> str:
    """The epic slug ``selector`` names in the initiative: an epic id (numbers
    compare as numbers), a slug, or a slug without its ``epic-`` prefix."""
    text = str(selector).strip()
    hits: list[str] = []
    for epic in status_view.epics:
        by_id = epic.id is not None and (
            epic.id == text or (text.isdigit() and epic.id.isdigit() and int(epic.id) == int(text))
        )
        if by_id or epic.slug in (text, f"epic-{text}"):
            hits.append(epic.slug)
    hits = list(dict.fromkeys(hits))
    if not hits:
        known = ", ".join(e.slug for e in status_view.epics) or "none"
        raise _TicketSelectorError(
            f"--epic {text!r} names no epic of the initiative (epics: {known})"
        )
    if len(hits) > 1:
        raise _TicketSelectorError(f"--epic {text!r} names more than one epic: {', '.join(hits)}")
    return hits[0]


def _ticket_story_ref(
    tree: tickettree.TicketTreeLike, next_view: ticketmodel.NextView, selector: str, epic: str
) -> str:
    """The ref of the one startable ticket ``selector`` names, through ``find``:
    a ticket ``next`` lists as ready to start or to refine (in ``epic`` when one
    is selected). ``find``'s no-match and ambiguity faults propagate."""
    row = tree.find(selector).row
    ref = row.ref
    label = tickets_source.row_label(row)
    if ref is None:
        raise _TicketSelectorError(
            f"--story {selector!r} names {label}, which has no ref: a tickets run never "
            "dispatches a backlog ticket"
        )
    if epic and row.epic != epic:
        raise _TicketSelectorError(f"--story {selector!r} names {ref}, which is not in {epic}")
    ready = (*next_view.ready_to_refine, *next_view.ready_to_start)
    if not any(r.ref == ref for r in ready):
        status = row.status or "no plan"
        raise _TicketSelectorError(
            f"--story {selector!r} names {ref}, which is not startable "
            f"(state {row.state}, plan {status})"
        )
    return ref


def _selector_ticket_tree(project: Path) -> tickettree.TicketTreeLike:
    """The tree ``run`` resolves a tickets run's selectors against: the project's
    installed ``tickets.py``, unpinned — no run exists yet."""
    return tickettree.TicketTree(project)


def _resolve_ticket_scope(
    tree: tickettree.TicketTreeLike,
    args: argparse.Namespace,
    views: tuple[ticketmodel.NextView, ticketmodel.StatusView] | None = None,
) -> tickets_source.PickScope | int:
    """A tickets run's ``--epic``/``--story`` selectors resolved against the active
    initiative (``views`` when the caller already read them), or exit 1 with the
    reason on stderr: no match, an ambiguous match, a ticket that is not
    startable, or a tree that cannot be read."""
    if args.epic is None and not args.story:
        return tickets_source.EVERYTHING
    try:
        next_view, status_view = views if views is not None else (tree.next(), tree.status())
        epic = _ticket_epic_slug(status_view, args.epic) if args.epic is not None else ""
        ref = _ticket_story_ref(tree, next_view, args.story, epic) if args.story else ""
    except _TicketSelectorError as e:
        print(f"tickets mode: {e}", file=sys.stderr)
        return 1
    except tickettree.TicketsError as e:
        print(f"tickets mode: tickets.py {e.kind}: {e}", file=sys.stderr)
        return 1
    return tickets_source.PickScope(epic, ref)


def _ticket_badge(row: ticketmodel.TicketRow) -> str:
    """`` [hitl, refine, plan-checkpoint, done-checkpoint]`` for the flags a tickets
    run pauses on, or ``""`` when it sets none. Shared spelling for the dry-run
    schedule and status."""
    marks = []
    if row.hitl:
        marks.append("hitl")
    if tickets_source.needs_refine(row):
        marks.append("refine")
    if row.plan_checkpoint:
        marks.append("plan-checkpoint")
    if row.done_checkpoint:
        marks.append("done-checkpoint")
    return f" [{', '.join(marks)}]" if marks else ""


def _predicted_pause(decision: tickets_source.PickDecision, max_stories: int | None) -> str:
    """The first pause a fresh tickets run would reach, as one line. A
    ``--max-stories 1`` run skips the first ticket's done checkpoint, as the
    engine's skip-if-last does once the cap is spent. A cap of 0 or less stops
    the run before its first pick, so it predicts no ticket at all."""
    if max_stories is not None and max_stories <= 0:
        return f"run would stop: --max-stories {max_stories} dispatches no ticket"
    if isinstance(decision, tickets_source.Halt):
        where = f" before {decision.key}" if decision.key else ""
        return f"run would pause{where} ({decision.stage}): {decision.detail}"
    if isinstance(decision, tickets_source.Skip):
        if decision.reason == tickets_source.SKIP_PARKED:
            return f"run would end: {', '.join(decision.waiting)} wait behind parked tickets"
        return "run would finish: no ticket is ready to start"
    row = decision.row
    if tickets_source.is_plan_halt_leg(row):
        return (
            f"run would pause after planning {decision.ref} (plan-checkpoint): "
            "approve the plan, then resume"
        )
    if row.done_checkpoint and max_stories != 1:
        return f"run would pause after {decision.ref} (story-checkpoint): done checkpoint"
    return f"no pause predicted before {decision.ref} finishes"


def _dry_run_tickets(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, spec_folder: str
) -> int:
    """Print what a tickets run would dispatch from the active initiative
    (:func:`_dry_run_ticket_block`), or, on a parent initiative, the chain it
    would build (:func:`_dry_run_chain`). Reads only — it never marks a ticket."""
    _warn_preflight_would_abort(paths, pol, require_tickets=True)
    _warn_bypass_dropped(pol, paths.config_root, ("dev", "review"))
    parent = _chain_parent(paths)
    if isinstance(parent, int):
        return parent
    if parent is not None:
        return _dry_run_chain(paths, pol, args, parent)
    return _dry_run_ticket_block(paths, pol, args, tickettree.TicketTree(paths.project))


def _chain_child_tag(child: ticketmodel.ChildInitiative, pick: initiativechain.ChildPick) -> str:
    """The dry run's tag for one child of a parent initiative, read from the
    re-judged child (``pick.children``): ``next`` (the child the run builds
    first), ``drained (the run closes it first)`` (in ``pick.closed``),
    ``done``/``dropped``, ``waiting``, ``no folder``, or ``ready`` (with why the
    pick passed it over, when it did)."""
    if pick.child is not None and child.slug == pick.child.slug:
        return "next"
    if child.slug in pick.closed:
        return "drained (the run closes it first)"
    if child.status in ("done", "dropped"):
        return child.status
    if not child.ready:
        return "waiting"
    if child.folder is None:
        return "no folder"
    why = next((p.why for p in pick.passed_over if p.slug == child.slug), None)
    return "ready" if why is None else f"ready, passed over ({why})"


def _dry_run_chain(
    paths: bmadconfig.ProjectPaths, pol, args: argparse.Namespace, parent: str
) -> int:
    """Print the chain a run of the parent initiative ``parent`` would build: its
    children in build order, each with its status, ticket counts, what it waits on
    and its tag (:func:`_chain_child_tag`); the first child's tickets block
    (:func:`_dry_run_ticket_block`, read through that child's folder); and the
    chain's predicted line. When no child can start, the line ``cmd_run`` ends the
    chain with stands in for the block.

    Never writes: the run's first step, closing drained children
    (:func:`_close_drained_children`), is not taken but re-judged — the pick is
    the one the tree would read once each drained child whose fresh pick finds
    nothing is closed (``_chain_pick(after_close=True)``), and the predicted line
    names those children. Each child's tag and waits come from that re-judged
    view (``pick.children``); its status and counts are the tree as it reads
    now. A close the run skips for a live or unfinished run or
    a refused store is not predicted. ``--max-stories`` caps the first child's
    listing; the cap's spend across later children is not predicted."""
    if args.epic is not None or args.story:
        print(_chain_selector_refusal(parent), file=sys.stderr)
        return 1
    project = paths.project
    folder = paths.initiative_folder
    assert folder is not None  # _chain_parent
    try:
        view = _chain_ticket_tree(project, parent).parent_next(folder)
        pick = _chain_pick(project, paths, parent, view, after_close=True)
        child_paths = None if pick.child is None else paths.with_initiative(pick.child.slug)
    except tickettree.TicketsError as e:
        print(f"tickets mode: tickets.py {e.kind}: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"tickets mode: initiative chain {parent}: {e}", file=sys.stderr)
        return 1
    print(
        f"tickets mode: parent initiative {parent} — {len(view.initiatives)} children "
        "in build order:"
    )
    for position, child in enumerate(pick.children, 1):
        status = initiativechain.prerequisite_status(view, child.slug)
        if child.folder is not None:
            closed, total = initiativechain.closed_tickets(child), child.counts.get("total", 0)
            status += f"; {closed} of {total} tickets closed"
        waits = ", ".join(
            f"{p} ({initiativechain.prerequisite_status(view, p)})" for p in child.waiting_on
        )
        line = f"  {position}. {child.slug}  ({status})  [{_chain_child_tag(child, pick)}]"
        print(line + (f"  waits on: {waits}" if waits else ""))
    closes = (
        f"; the run closes drained {', '.join(pick.closed)} before its first pick"
        if pick.closed
        else ""
    )
    if pick.child is None or child_paths is None:
        print(f"\npredicted: {_chain_end_line(parent, pick.end or '', pick)}{closes}")
        return 0
    print()
    tree = _chain_ticket_tree(project, parent, child_paths.initiative_folder)
    if (rc := _dry_run_ticket_block(child_paths, pol, args, tree)) != 0:
        return rc
    print(
        f"predicted: chain starts with {pick.child.slug}; later children are chosen "
        f"as each finishes{closes}"
    )
    return 0


def _dry_run_ticket_block(
    paths: bmadconfig.ProjectPaths,
    pol,
    args: argparse.Namespace,
    tree: tickettree.TicketTreeLike,
) -> int:
    """Print what a tickets run of ``paths``' active initiative would dispatch,
    read through ``tree``: the startable tickets in build order with their
    dispatch lines, the pause a fresh run would reach first, the group counts and
    the tree's problems. Reads the tree with ``tickets.py next``/``status`` only."""
    try:
        next_view = tree.next()
        status_view = tree.status()
    except tickettree.TicketsError as e:
        print(f"tickets mode: tickets.py {e.kind}: {e}", file=sys.stderr)
        return 1
    scope = _resolve_ticket_scope(tree, args, (next_view, status_view))
    if isinstance(scope, int):
        return scope
    decision = _fresh_pick(next_view, status_view, scope)
    rank = tickets_source.build_order(status_view)
    last = len(rank)
    ready = sorted(
        (
            row
            for row in (*next_view.ready_to_refine, *next_view.ready_to_start)
            if row.ref is not None and scope.admits(row)
        ),
        key=lambda row: rank.get(tickets_source.row_label(row), last),
    )
    if args.max_stories is not None:
        ready = ready[: args.max_stories]
    print(
        f"tickets mode: initiative {paths.active_initiative or next_view.folder} — "
        f"{len(ready)} ready of {len(status_view.tickets)} tickets (gates={pol.gates.mode})"
    )
    if (events_dir := _events_dir_preview(paths.project)) is not None:
        print(f"  env (every session): BMAD_LOOP_EVENTS_DIR={events_dir}")
    print("build order (initiative epic table, then entry order):")
    dev_skill = _dev_skill_for_role(pol, paths, "dev")
    for position, row in enumerate(ready, 1):
        status = row.status or "no plan"
        print(f"\n  {position}. {row.ref}  ({status}){_ticket_badge(row)}  {row.title}")
        plan_halt = tickets_source.is_plan_halt_leg(row)
        dispatch = tickets_source.dispatch_invocation(
            dev_skill,
            tickets_source.row_label(row),
            thorough=tickets_source.wants_thorough(pol.tickets.thorough_review, row.risk),
            plan_halt=plan_halt,
        )
        print(f"    dev:    {_render_invocation(pol, paths.config_root, 'dev', dispatch)}")
        env = f"BMAD_LOOP_MODE=1 BMAD_LOOP_STORY_KEY={row.ref}"
        if plan_halt:
            env += " BMAD_LOOP_PLAN_HALT=1"
        print(f"    env:    {env}")
    print(f"\npredicted: {_predicted_pause(decision, args.max_stories)}")
    if next_view.backlog is not None:
        backlog = str(sum(len(next_view.backlog.group(g)) for g in ticketmodel.NEXT_GROUPS))
    else:
        backlog = "unreadable" if next_view.backlog_error is not None else "0"
    counts = " ".join(f"{g}={len(next_view.group(g))}" for g in ticketmodel.NEXT_GROUPS)
    print(f"groups: {counts} backlog={backlog}")
    for problem in dict.fromkeys((*next_view.problems, *status_view.problems)):
        print(f"problem: {problem}")
    return 0


# `run --dry-run`'s queue printer, one entry per work source (held exhaustive over
# `worksource.SOURCES` by tests/test_worksource.py).
_DRY_RUNNERS: dict[str, Callable[[bmadconfig.ProjectPaths, Any, argparse.Namespace, str], int]] = {
    worksource.SOURCE_SPRINT: _dry_run_sprint,
    worksource.SOURCE_STORIES: _dry_run_stories,
    worksource.SOURCE_TICKETS: _dry_run_tickets,
}


def _print_sprint_status(state: RunState, project: Path) -> None:
    """``status``'s queue footer for a sprint-status run: the board's remaining
    actionable stories, or nothing when the config or board cannot be read."""
    try:
        paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
        ss = sprintstatus.load(paths.sprint_status)
        remaining = [s.key for s in ss.stories if s.status in sprintstatus.ACTIONABLE_STATUSES]
        print(f"sprint backlog remaining: {len(remaining)}")
    except (bmadconfig.BmadConfigError, sprintstatus.SprintStatusError):
        pass


def _print_stories_status(state: RunState, project: Path) -> None:
    """The stories-mode board for `status`: id, live on-disk state, checkpoint
    markers and title, read from the run's pinned spec folder. Mode-aware
    counterpart of the sprint-backlog line — the run stamped ``source`` and
    ``spec_folder`` at start, so no flag is needed to re-derive the mode."""
    folder = stories_mod.resolve_spec_folder(multirepo.documents_root(project), state.spec_folder)
    try:
        rows = stories_mod.story_rows(folder)
    except stories_mod.StoriesError as e:
        print(f"stories: {e} (spec folder: {folder})")
        return
    done = sum(1 for r in rows if r.label == stories_mod.DONE)
    print(f"stories: {done}/{len(rows)} done  ({folder}/stories.yaml)")
    for row in rows:
        print(
            f"  {row.position:2d}. {row.id:12s} {row.label:16s}"
            f"{_checkpoint_badge(row)}  {row.title}"
        )


def _owed_post_landing_label(task: StoryTask) -> str:
    if task.ticket_park_pending:
        return "blocked"
    return "done" if task.ticket_done_pending else "built"


def _status_ticket_tree(
    project: Path, pinned_initiative: str | None, *, folder: Path | None = None
) -> tickettree.TicketTreeLike:
    """The tree ``status`` reads a tickets run's board from: the project's
    installed ``tickets.py``, pinned to the run's initiative (a chained run's
    parent), so a board for another initiative is never shown under this run;
    ``folder`` is a parent's child folder to read through
    (:func:`runs.recorded_tree_pin`)."""
    return tickettree.TicketTree(
        multirepo.documents_root(project), pinned_initiative=pinned_initiative, folder=folder
    )


def _print_tickets_status(state: RunState, project: Path) -> None:
    """``status``'s queue footer for a tickets run: the initiative's board, read
    live through ``tickets.py status`` (pinned to the run's initiative) — the
    state counts, then one block per epic in build order with each ticket's plan
    status, flags and this run's phase for the tickets it touched. A tree that
    cannot be read is printed as such, never dropped (``status`` still exits 0).
    Then every shared-store write still owed after its code landed: a latched
    mark, or a store-repository commit that failed (the latch is kept until it
    lands)."""
    folder = f"  ({state.initiative_folder})" if state.initiative_folder else ""
    print(f"tickets: initiative {state.initiative or '(none)'}{folder}")
    if state.ticket_epic_filter or state.story_filter:
        selected = " ".join(
            f"{flag} {value}"
            for flag, value in (
                ("--epic", state.ticket_epic_filter),
                ("--story", state.story_filter),
            )
            if value
        )
        print(f"tickets: this run is limited to {selected}")
    try:
        pin, tree_folder = runs.recorded_tree_pin(state, project, project)
        status_view = _status_ticket_tree(project, pin, folder=tree_folder).status()
    except bmadconfig.BmadConfigError as e:
        print(f"tickets board unavailable: {e}")
    except tickettree.TicketsError as e:
        print(f"tickets board unavailable: tickets.py {e.kind}: {e}")
    else:
        _print_tickets_board(state, status_view)
    owed = [
        f"{key} ({_owed_post_landing_label(task)})"
        for key, task in state.tasks.items()
        if task.ticket_park_pending or task.ticket_done_pending or task.ticket_commit_pending
    ]
    if owed:
        print(
            f"tickets: mark or store commit owed after landing: {', '.join(owed)} "
            "— see the journal's store-commit-* rows; a resume retries"
        )


def _print_tickets_board(state: RunState, status_view: ticketmodel.StatusView) -> None:
    """The board body: counts by derived state, then the tickets grouped by epic
    in the initiative's build order (tickets of no listed epic last)."""
    rows = status_view.tickets
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.state] = counts.get(row.state, 0) + 1
    tally = " · ".join(f"{n} {name}" for name, n in counts.items()) or "no tickets"
    print(f"tickets: {tally}  ({len(rows)} total)")
    groups: dict[str, list[ticketmodel.TicketRow]] = {e.slug: [] for e in status_view.epics}
    for row in rows:
        groups.setdefault(row.epic, []).append(row)
    # An epic the initiative declares and nobody sliced yet has no folder.
    epic_status = {
        e.slug: "not sliced yet" if e.folder is None else e.status for e in status_view.epics
    }
    for slug, members in groups.items():
        done = sum(1 for r in members if r.state in ("done", "dropped"))
        closure = state.ticket_epic_closures.get(slug)
        notes = [epic_status.get(slug) or "not in the initiative table"]
        if closure:
            notes.append(f"closure {closure}")
        print(f"  {slug}  {done}/{len(members)} done  ({', '.join(notes)})")
        for row in members:
            label = tickets_source.row_label(row)
            task = state.tasks.get(label)
            mine = f"  [run: {phase_label(task.phase)}]" if task is not None else ""
            plan = row.status or "no plan"
            print(
                f"    {label:8s} {row.state:12s} {plan:14s}{_ticket_badge(row)}  {row.title}{mine}"
            )
    for problem in status_view.problems:
        print(f"tickets: problem: {problem}")


# `status`'s queue footer, one entry per work source (held exhaustive over
# `worksource.SOURCES` by tests/test_worksource.py).
_STATUS_PRINTERS: dict[str, Callable[[RunState, Path], None]] = {
    worksource.SOURCE_SPRINT: _print_sprint_status,
    worksource.SOURCE_STORIES: _print_stories_status,
    worksource.SOURCE_TICKETS: _print_tickets_status,
}


def _start_sweep(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    pol,
    *,
    prompting: bool,
    decisions_only: bool,
    max_bundles: int | None,
    repeat: bool | None = None,
    max_cycles: int | None = None,
    trigger: str,
    only_ids: tuple[str, ...] | None = None,
    min_severity: str | None = None,
    run_id: str | None = None,
    profiles=None,
    on_started: Callable[[], None] | None = None,
    plugin_grants: GrantSet,
    parent_initiative: str | None = None,
    owner_run: str | None = None,
) -> int:
    # The composition (run dir + state + pid + sweep.json + adapters + engine)
    # lives in runsetup; this stays compose -> render. SweepEngine and
    # _make_adapters are handed in from this module's namespace so the test suite's
    # `monkeypatch.setattr(cli, "SweepEngine"/"_make_adapters", ...)` still applies.
    #
    # `profiles` is the auto-sweep gate's frozen resolution (#461 point 4) — it
    # both stamps the pin and builds the adapters, so neither re-reads
    # profiles/*.toml after the gate compared it. `cmd_sweep` passes None: a human
    # started that one, so a fresh read is the point.
    #
    # `on_started` is the auto-sweep parent's latch, likewise absent for
    # `cmd_sweep`; `compose_sweep` fires it at the boundary where this child owns a
    # published, resumable run dir.
    #
    # `plugin_grants` is required, with no default, for the reason `_sweep_factory`
    # requires it: the launch's frozen read (#496/#497). A default would let a new
    # caller silently refuse every granted plugin — or tempt one to read the store
    # here, below the launch.
    #
    # `parent_initiative` is a chained child's parent, for its run-end sweep
    # (`_sweep_factory`); `paths` are then the child's. None for every other sweep.
    #
    # `owner_run` is the id of the run whose engine launched this auto-sweep in its
    # own process (`_sweep_factory`), pinned on the child so `stop` of that run and
    # its engine's wait reach this sweep's worker runs. None for `cmd_sweep`.
    composed = runsetup.compose_sweep(
        project=project,
        paths=paths,
        policy=pol,
        run_id=run_id,
        prompting=prompting,
        decisions_only=decisions_only,
        max_bundles=max_bundles,
        repeat=repeat,
        max_cycles=max_cycles,
        only_ids=only_ids,
        min_severity=min_severity,
        trigger=trigger,
        make_adapters=_make_adapters,
        sweep_engine_cls=SweepEngine,
        trusted_config_digest=_trusted_config_digest(pol, project, profiles=profiles),
        profiles=profiles,
        on_started=on_started,
        plugin_grants=plugin_grants,
        parent_initiative=parent_initiative,
        owner_run=owner_run,
    )
    _warn_bypass_dropped(
        pol,
        project,
        ("triage", "dev", "review"),
        profiles=profiles,
        journal=composed.journal,
    )
    _warn_hook_relay_unregistered(
        pol,
        project,
        ("triage", "dev", "review"),
        profiles=profiles,
        journal=composed.journal,
    )
    _warn_prior_sweep_closes(project, composed.run_id, composed.journal)
    print(f"sweep {composed.run_id} starting (attach: bmad-loop attach)")
    summary = composed.engine.run()
    print(summary.render())
    return ExitCode.FAILURE if summary.crashed and only_ids is not None else ExitCode.OK


def _sweep_factory(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    trusted_digest: str,
    *,
    plugin_grants: GrantSet,
    parent_initiative: str | None = None,
):
    """Child-sweep launcher injected into story-run engines. Auto-triggered
    sweeps are unattended: never prompt, never run decision bundles.

    The returned callable implements :class:`engine.SweepFactory`: every refusal
    below raises *before* the keyword-only ``started`` thunk can fire, which is
    what leaves the parent run's trigger unspent for a child that never launched.

    ``trusted_digest`` is the caller's launch-time :func:`runsetup.config_digest`
    — the integrity pin for the config this factory re-reads from disk below.
    Required, with no default: an omitted baseline would silently disable the
    refusal, which is the failure mode a security gate can least afford. The
    re-read happens once and is frozen, so the gate validates the bytes the child
    actually launches from rather than a separate read of the same files.

    ``plugin_grants`` is the launch's plugin grant set (#496/#497), read once by the
    human-present caller (`_launch_plugin_grants`) and held here, in the closure,
    beside ``trusted_digest`` — required and keyword-only for the same reason.
    Unlike policy.toml it is NEVER re-read in ``factory``: the grant store is what
    vouches for plugin bytes, and a session that can write a plugin dir mid-run can
    wait for the next trigger; a store read here would let a grant recorded after
    launch (by anyone) bless code no human launched. The child's registry build
    judges the plugins on disk against these launch grants, so a plugin swapped
    after launch raises out of the engine build — before ``started`` — and the
    parent records ``sweep-auto-not-started``.

    ``parent_initiative`` is the launching run's ``RunState.parent_initiative``:
    for a chained child it is the parent, ``paths`` are re-rooted on the child
    (``runs.paths_for_state``), and the child sweep works the child's ledger and
    records the parent as its pin (``runsetup.compose_sweep``). None otherwise."""

    def factory(trigger: str, *, started: Callable[[], None]) -> None:
        pol = policy_mod.load(_policy_path(project))
        # Read the agent-writable config EXACTLY ONCE, here, and run the child off
        # these two objects: `pol` and `profiles` are threaded through the gate
        # below, the pin `_start_sweep` stamps, and `make_adapters`. Before this
        # the gate hashed its own `get_profile` read while the adapters took a
        # later one, so a session that leaves a background writer alternating a
        # benign and a hostile profiles/*.toml only had to land the benign copy on
        # the digest's read — and losing a round costs it nothing, since the
        # refusal is swallowed by `_maybe_auto_sweep` and the next trigger deals
        # again. Freezing the read is the fix; narrowing the window is not.
        profiles = runsetup.resolve_profiles(pol, project)
        # #461 point 4. This reload is the ONE path where a mid-run rewrite of the
        # agent-writable config reaches host code execution with no human
        # initiating the change: the driven sessions can write policy.toml and
        # profiles/*.toml, and this factory re-reads both on a trigger the engine
        # raised, not an operator. The parent loop is already safe — it froze its
        # Policy at launch — and the two documented human-present mid-run edits
        # (the TUI live-edit, resume-to-fix-a-setting) stay trusted; resume only
        # warns. So refuse here and only here.
        #
        # ABLATION GUARDS: deleting this block must fail
        # test_auto_sweep_refuses_a_rewritten_verify_command,
        # test_auto_sweep_refuses_a_rewritten_profile_binary, and
        # test_auto_sweep_refuses_a_widened_plugin_allowlist in tests/test_cli.py.
        if runsetup.config_digest(pol, project, profiles=profiles) != trusted_digest:
            raise RuntimeError(
                "policy.toml/profiles changed under a running loop before an auto-sweep"
                " — refusing the child sweep; no human initiated this config change."
                " Run `bmad-loop sweep` yourself to proceed under the new config."
            )
        # Raise rather than return the rc the other three sites return. By the time
        # the engine calls this it has journaled `sweep-auto-trigger`, and it reads
        # a plain return as a child that ran — latching the trigger on one whether
        # or not `started` fired — so a bare decline would be recorded as
        # `sweep-auto-finished`, which `engine.py` defines as "a clean completion
        # from the parent's perspective": a child sweep that ran and finished when
        # none was ever launched. Raising lands on the `sweep-auto-not-started` +
        # notify path the `load` above already takes on an unparseable policy.toml,
        # which is the same kind of event — the config on disk changed under a run
        # that had already started.
        conflict = bmadconfig.worktree_isolation_conflict(paths, pol.unit_isolation)
        if conflict is not None:
            raise RuntimeError(conflict)
        # a chained child's sweep works the child's store: `paths` are re-rooted on it
        chained: dict[str, Any] = (
            {} if parent_initiative is None else {"initiative": paths.active_initiative}
        )
        store = ticketstore.store_conflict(
            project, _sweep_store_source(paths, pol), pol.unit_isolation, **chained
        )
        if store is not None:
            raise RuntimeError(store)
        # Same refusal as the three rc-returning sites, same raise-not-return reason
        # as the two above it. A `GitError` here needs no arm of its own: it is
        # already an exception, and this factory's contract is that any raise before
        # `started` leaves the parent's trigger unspent.
        if (found := verify.git_below_floor(paths.project)) is not None:
            raise RuntimeError(verify.under_floor_git_message(found))
        # The child's triage sessions dispatch `/bmad-loop-sweep` from this `pol`'s
        # triage tree; a deleted or partial skill would stall each one at `Unknown
        # command`. Raise, not return, for the reason above. The tree comes off the
        # frozen `profiles` read, not `_triage_trees`' fresh one, so the probe asks
        # about the exact tree the child is about to launch into.
        triage_tree = profiles["triage"].skill_tree
        if sweep_problems := install.missing_sweep_skill(project, [triage_tree]):
            raise RuntimeError("; ".join(p.message for p in sweep_problems))
        # The launching run: this factory runs inside its engine, which claimed
        # its run dir as the owner (`runs.set_owner_run_dir`). The child pins it
        # (`RunState.owner_run`), the one link `stop` and the parent's wait use to
        # find this nested sweep's worker runs.
        owner_dir = runs.owner_run_dir()
        # The launch's grants, from the closure — never `store.load_grants` here.
        # ABLATION GUARDS: re-reading the store in this factory must fail
        # test_auto_sweep_holds_the_launch_grants_not_the_store, and deleting the
        # registry's fatal gate must fail
        # test_auto_sweep_refuses_a_plugin_swapped_after_launch, in tests/test_cli.py.
        _start_sweep(
            project,
            paths,
            pol,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            trigger=trigger,
            only_ids=None,
            min_severity=None,
            profiles=profiles,
            on_started=started,
            plugin_grants=plugin_grants,
            parent_initiative=parent_initiative,
            owner_run=None if owner_dir is None else owner_dir.name,
        )

    return factory


def cmd_sweep(args: argparse.Namespace) -> int:
    if (rc := _reject_bad_run_id(args.run_id)) is not None:
        return rc
    project = _project(args)
    paths = bmadconfig.load_paths(project)

    only_arg = getattr(args, "only", None)
    min_severity = getattr(args, "min_severity", None)
    if only_arg is not None and min_severity is not None:
        print("--only cannot combine with --min-severity", file=sys.stderr)
        return ExitCode.FAILURE

    if args.before is not None and not args.archive:
        print("--before requires --archive", file=sys.stderr)
        return ExitCode.FAILURE

    if args.archive:
        if (
            args.decisions_only
            or args.repeat is not None
            or args.max_bundles is not None
            or args.max_cycles is not None
            or args.no_prompt
            or args.run_id is not None
            or only_arg is not None
            or min_severity is not None
        ):
            print(
                "--archive cannot combine with --decisions-only, --repeat, "
                "--max-bundles, --max-cycles, --no-prompt, --run-id, --only, "
                "or --min-severity",
                file=sys.stderr,
            )
            return ExitCode.FAILURE
        return _sweep_archive(project, paths, args)

    if policy_mod.load_workspace(_policy_path(project)).enabled:
        print(
            "error: sweep does not support a workspace: a ledger entry does not say which code "
            "repositories it concerns",
            file=sys.stderr,
        )
        return ExitCode.FAILURE

    try:
        only_ids = _parse_sweep_only(only_arg) if only_arg is not None else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return ExitCode.FAILURE

    pol = policy_mod.load(_policy_path(project))

    if args.dry_run:
        return _sweep_dry_run(paths, pol, only_ids=only_ids, min_severity=min_severity)

    if (rc := _reject_under_floor_git(paths.project)) is not None:
        return rc

    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    # a sweep works its ledger's store: the ticket store on v7
    if (rc := _reject_store_topology(project, pol, _sweep_store_source(paths, pol))) is not None:
        return rc

    if not verify.worktree_clean(paths.repo_root, project=paths.project):
        print("git worktree is not clean — commit or stash first", file=sys.stderr)
        return 1

    # #496/#497: read once and refuse before the run dir exists, as in `cmd_run`.
    plugin_grants = _launch_plugin_grants(project)
    if not _require_base_skills(project, pol, paths.repo_root, plugin_grants):
        return 1

    if not _require_sweep_skill(project, pol):
        return 1

    _reconcile_stale(project, paths, pol)

    if (rc := _reject_plugin_trust(paths, pol, plugin_grants)) is not None:
        return rc

    return _start_sweep(
        project,
        paths,
        pol,
        prompting=not args.no_prompt,
        decisions_only=args.decisions_only,
        max_bundles=args.max_bundles,
        repeat=args.repeat,
        max_cycles=args.max_cycles,
        only_ids=only_ids,
        min_severity=min_severity,
        trigger="cli",
        run_id=args.run_id,
        plugin_grants=plugin_grants,
        # a human-started sweep works the active initiative's ledger, never a child's
        parent_initiative=None,
    )


def _sweep_archive(project: Path, paths: bmadconfig.ProjectPaths, args: argparse.Namespace) -> int:
    """`bmad-loop sweep --archive`: move closed deferred-work entries to a
    sibling archive file. A self-contained sub-mode — no worktree, no
    preflight, no LLM. Refuses while any engine run is live or unverifiably
    so: this is the one out-of-band ledger writer, and a concurrent close or
    harvest landing between its read and its writes would be silently
    clobbered. An unverifiable pid is treated as live — a write op takes the
    conservative side, unlike the cleanup guards which only warn.

    Run dirs are enumerated raw (:func:`runs.all_run_dirs`) rather than through
    the ``state.json``-gated :func:`runs.list_run_dirs`: a run whose state file
    was removed still owns its ``engine.pid`` and still writes this ledger, and
    the gated view would report it as no run at all. An unreadable runs root
    answers nothing, so it refuses too — same conservative side."""
    # The pid-liveness gate below is now belt-and-braces: `archive_closed` takes
    # the cross-process ledger lock beneath it (#286/#469), so a run that started
    # after this check still cannot interleave its writes with the archive's. The
    # gate STAYS, because its semantics are deliberately coarser than the lock's:
    # the lock only serializes the two writers' read->edit->write cycles, while
    # the gate refuses to rewrite the archive AT ALL while any run is live —
    # including a run that would merely be surprised to find its open entries
    # moved out from under a plan it has already read. Removing it would trade a
    # refusal a human can act on for a race the lock does not cover.
    run_dirs = runs.all_run_dirs(project)
    if run_dirs is None:
        print(
            f"cannot list runs under {project / runs.RUNS_DIR} — "
            "refusing to archive ledger entries",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    for run_dir in run_dirs:
        if runs.engine_liveness(run_dir) != "dead":
            print(
                f"run {run_dir.name} may still be live — stop it before archiving ledger entries",
                file=sys.stderr,
            )
            return ExitCode.FAILURE
    ledger = paths.deferred_work
    # Call the primitive BEFORE reporting a missing ledger, and report the
    # missing ledger from its empty result. `archive_closed` validates `before`
    # ahead of its own presence guard precisely so a malformed date fails the
    # same way whether or not a ledger exists; short-circuiting here first put
    # that back, and `--before not-a-date` then exited 0 on a project that
    # happens to have no ledger today and 1 on one that does — the same
    # invocation graded by optional project data rather than by its own shape
    # (#711 review). The call is safe on a missing file: it short-circuits to
    # an empty list without writing.
    #
    # The post-report presence probe sits INSIDE the same `try`, as `stat` +
    # `S_ISREG` (DW-265). It is reachable only in the window after
    # `archive_closed`'s own guard answered without raising, but a probe that
    # raised a traceback out of the CLI (Python 3.13, where `is_file()` raises
    # EACCES) or reported "no deferred-work ledger" after a successful archive
    # (3.14, where `is_file()` suppresses every OS error and answers False) is
    # still wrong; a refused probe now reaches the FAILURE arm below, whose
    # message already says the ledger could not be read.
    try:
        archived = deferredwork.archive_closed(
            ledger,
            before=args.before,
            dry_run=args.dry_run,
        )
        try:
            present = S_ISREG(ledger.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            present = False
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return ExitCode.FAILURE
    except (OSError, deferredwork.LedgerReadFault, runs.StateRootError) as exc:
        # `archive_closed` serializes on the ledger's sidecar lock (#286/#469).
        # Acquisition raises `OSError` (a rival holder outlasting the blocking
        # retry, or an unwritable locks dir); deriving the sidecar's path raises
        # `runs.StateRootError` — NOT an OSError — when the environment names no
        # usable state root; pre-lock probes and atomic writes raise `OSError`,
        # while the authoritative read wraps OS faults as `LedgerReadFault`
        # (DW-279). Naming the lock makes the message actionable — a bare
        # `error: [Errno 11] ...` from a command with no other lock in sight reads as a bug in the archive — but
        # the message must not ASSERT contention, or a full disk sends the
        # operator hunting a rival process that was never there. So it names both
        # possibilities and lets the carried cause decide between them. Existing
        # FAILURE path, no new exit code, and `--archive` has no --json arm.
        print(
            f"error: cannot archive the deferred-work ledger ({exc}) — another "
            "bmad-loop process may hold its ledger lock, or the ledger or its "
            "archive could not be read or written",
            file=sys.stderr,
        )
        return ExitCode.FAILURE
    if not present:
        print(f"no deferred-work ledger at {ledger}")
        return ExitCode.OK
    archive_path = ledger.parent / deferredwork.ARCHIVE_REL
    if not archived:
        print("no closed entries to archive")
        return ExitCode.OK
    noun = "entry" if len(archived) == 1 else "entries"
    if args.dry_run:
        print(f"would archive {len(archived)} {noun}:")
        for dw_id in archived:
            print(f"  {dw_id}")
        return ExitCode.OK
    print(f"archived {len(archived)} {noun} to {archive_path}:")
    for dw_id in archived:
        print(f"  {dw_id}")
    print("note: if the ledger is tracked, commit both files to make the move durable")
    return ExitCode.OK


def _parse_sweep_only(value: str) -> tuple[str, ...]:
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError("--only requires a comma-separated list of DW-<n> ids")
    malformed = [part for part in parts if not DW_ID_RE.fullmatch(part)]
    if malformed:
        raise ValueError("--only contains malformed ids: " + ", ".join(malformed))
    return tuple(dict.fromkeys(parts))


def _sweep_dry_run(
    paths: bmadconfig.ProjectPaths,
    pol,
    *,
    only_ids: tuple[str, ...] | None = None,
    min_severity: str | None = None,
) -> int:
    # Before the no-ledger early return below: a broken install is worth saying so
    # about whether or not there is anything to sweep.
    _warn_preflight_would_abort(paths, pol, require_sweep=True)
    ledger = paths.deferred_work
    # OBSERVATION arm of the ledger-read contract (DW-146): this listing writes
    # nothing, but it is an OPERATOR SURFACE, so degrading to an empty document
    # would report "0 open" for a ledger nobody could read — a fabricated listing
    # is worse than no listing. Say which file and which fault, and fail.
    # Absence is taken from the reader's own `("", None)` answer rather than an
    # `is_file()` pre-gate (DW-265): that gate suppressed every OS error on
    # Python 3.14 and answered False, printing "no deferred-work ledger" for a
    # refused one (and raised a traceback out of the CLI on 3.11–3.13), so the
    # DW-254 attributed fault below was shadowed before the reader was asked. A
    # 0-byte ledger answers the same empty text and is reported as absent too —
    # deliberate, it holds nothing to list.
    text, fault = deferredwork.read_for_observation(ledger)
    if fault is not None:
        print(f"error: {ledger} cannot be read ({fault})", file=sys.stderr)
        return ExitCode.FAILURE
    if not text:
        if only_ids is not None:
            try:
                select_entries((), only_ids=only_ids, validate_only=True)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return ExitCode.FAILURE
        print(f"no deferred-work ledger at {ledger}")
        return 0
    entries = deferredwork.parse_ledger(text)
    open_entries = [e for e in entries if e.open]
    legacy = deferredwork.parse_legacy(text)
    highest_suffix = max(
        (entry.id.removeprefix("DW-").lstrip("0") or "0" for entry in entries),
        key=decimal_digits_key,
        default="0",
    )
    next_suffix = increment_decimal_digits(highest_suffix)
    projected_legacy = []
    for entry in legacy:
        projected_legacy.append((f"DW-{next_suffix}", entry))
        next_suffix = increment_decimal_digits(next_suffix)
    projected_open = [(dw_id, entry) for dw_id, entry in projected_legacy if not entry.done]
    closed = len(entries) - len(open_entries)
    print(f"{ledger}: {len(open_entries)} open, {closed} closed/non-open")
    try:
        selection = select_entries(
            entries,
            only_ids=only_ids,
            min_severity=min_severity,
            validate_only=only_ids is None,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return ExitCode.FAILURE
    if only_ids is not None:
        available = {entry.id for entry in open_entries} | {dw_id for dw_id, _ in projected_open}
        unavailable = [dw_id for dw_id in only_ids if dw_id not in available]
        if unavailable:
            print(
                "error: --only ids must exist and be open: " + ", ".join(unavailable),
                file=sys.stderr,
            )
            return ExitCode.FAILURE
    shown = selection.selected if only_ids is not None or min_severity is not None else open_entries
    for entry in shown:
        print(f"  {entry.id:8s} {entry.title}")
    if selection.excluded:
        print("excluded by sweep selector:")
        for entry in selection.excluded:
            print(f"  {entry.id:8s} {entry.title}")
    if selection.missing_severity:
        print("excluded for missing or unrecognized severity:")
        for entry in selection.missing_severity:
            print(f"  {entry.id:8s} {entry.title}")
    legacy_open = [e for e in legacy if not e.done]
    projected_selected = projected_open
    projected_excluded: list[tuple[str, deferredwork.LegacyEntry]] = []
    projected_missing_severity: list[tuple[str, deferredwork.LegacyEntry]] = []
    if only_ids is not None:
        requested = set(only_ids)
        projected_selected = [item for item in projected_open if item[0] in requested]
        projected_excluded = [item for item in projected_open if item[0] not in requested]
    elif min_severity is not None:
        floor = SEVERITY_ORDER[min_severity]
        projected_selected = [
            (dw_id, entry)
            for dw_id, entry in projected_open
            if entry.severity is not None and SEVERITY_ORDER[entry.severity] >= floor
        ]
        selected_keys = {entry.key for _, entry in projected_selected}
        projected_excluded = [
            (dw_id, entry)
            for dw_id, entry in projected_open
            if entry.severity is not None and entry.key not in selected_keys
        ]
        projected_missing_severity = [
            (dw_id, entry) for dw_id, entry in projected_open if entry.severity is None
        ]
    if legacy:
        print(
            f"plus {len(legacy)} legacy (pre-DW-format) entries, {len(legacy_open)} open"
            " — a sweep would first migrate them to DW format"
        )
        if projected_selected:
            print("projected legacy selection (pre-migration; provisional ids):")
        for dw_id, entry in projected_selected:
            print(f"  {dw_id:8s} {entry.title}  [pre-migration projection]")
        if min_severity is not None and projected_selected:
            print(
                f"{len(projected_selected)} matching legacy entr"
                f"{'y' if len(projected_selected) == 1 else 'ies'} will be migrated then triaged"
            )
        if projected_excluded:
            print("projected legacy entries excluded by sweep selector:")
            for dw_id, entry in projected_excluded:
                print(f"  {dw_id:8s} {entry.title}  [pre-migration projection]")
        if projected_missing_severity:
            print("projected legacy entries excluded for missing or unrecognized severity:")
            for dw_id, entry in projected_missing_severity:
                print(f"  {dw_id:8s} {entry.title}  [pre-migration projection]")
    if selection.selected or projected_selected:
        # Before the projected-legacy early return below: a sweep launches triage
        # and then dev + review for its bundles, whichever preview branch prints.
        _warn_bypass_dropped(pol, paths.config_root, ("triage", "dev", "review"))
        print("a sweep would triage the open entries in one LLM session, then run bundles")
        if projected_selected and (only_ids is not None or min_severity is not None):
            print(
                "  triage: projected legacy ids are provisional; semantic duplicate merging may "
                "compact them, and the real run revalidates --only against the actual "
                "post-migration universe"
            )
            return 0
        prompt = "/bmad-loop-sweep"
        if only_ids is not None or min_severity is not None:
            selected_ids = {entry.id for entry in selection.selected}
            ordered = (
                [dw_id for dw_id in only_ids if dw_id in selected_ids]
                if only_ids is not None
                else [entry.id for entry in selection.selected]
            )
            prompt += " --only " + ",".join(ordered)
        print(f"  triage: {_render_invocation(pol, paths.config_root, 'triage', prompt)}")
    return 0


def _prepare_resume_locked(project: Path, run_dir: Path, *, accept_baseline: bool = False):
    """Publish resume state while the caller holds this run's state lock.

    ``accept_baseline`` is `resume --accept-baseline` (DW-371). It is written onto
    ``state.accept_baseline`` on EVERY resume — False included — so a plain, TUI,
    or `resolve` resume clears a latch a paused `--accept-baseline` resume left."""
    # An id that aliases a control session (`ctl` / `ctl-<16hex>` —
    # runs.run_id_aliases_control_session; NOT the mint's broader reservation,
    # since a historical `ctl-foo` run has a genuine agent session and resumes
    # safely) can reach here only from a run dir an OLDER release persisted:
    # minting refuses the shape, but validation never sees what is already on
    # disk. Driving such a run is not possible — its agent session name IS the
    # control session's, so the relaunch would adopt the live control session —
    # and the refusal names the way out instead of just the wall: stop/delete
    # work on the run dir and, via the kill_session chokepoint, never touch any
    # session under this name. This is `resume`'s gate and the backstop for any
    # future caller; `resolve` gates AT ENTRY (cmd_resolve), because its flow
    # runs the interactive session and re-arms the escalation before reaching
    # here, and a refusal after those is a refusal after the side effects.
    if runs.run_id_aliases_control_session(run_dir.name):
        print(
            f"run {run_dir.name}: cannot resume — its agent session name "
            f"({runs.session_name(run_dir.name)}) is the control session's own, so "
            "driving it would take over the live control session (ids of this shape "
            "are now refused at creation; this run predates that). The run directory "
            "and any worktree are intact: recover the work by hand, then remove the "
            f"run with `bmad-loop delete {run_dir.name}` — stop and delete do not "
            "touch any session under this name",
            file=sys.stderr,
        )
        return 1
    state = load_state(run_dir)
    if state.finished:
        print(f"run {run_dir.name} already finished", file=sys.stderr)
        return 1
    # A story run resumes only from a source this version can drive: one a newer
    # bmad-loop persisted is refused rather than rebuilt as a sprint run, and a
    # registered source whose runs land later is refused the way `run` refuses it.
    # Ahead of every side effect below. A sweep's `source` is its launch default and
    # never selects its engine.
    if (refusal := _unresumable_source(state)) is not None:
        print(f"cannot resume {run_dir.name}: {refusal}", file=sys.stderr)
        return 1
    paths = bmadconfig.load_paths(project, want_tickets=runs.resolves_as_tickets(state))
    sweep_options = None
    if state.run_type == "sweep":
        try:
            runsetup.validate_sweep_options_version(state.sweep_options_version)
            sweep_options = runsetup.load_sweep_resume_options(
                run_dir,
                required=state.sweep_options_version >= runsetup.SWEEP_OPTIONS_VERSION,
                expected_digest=(
                    state.sweep_options_digest
                    if state.sweep_options_version == runsetup.SWEEP_OPTIONS_VERSION
                    else None
                ),
            )
        except runsetup.SweepOptionsError as exc:
            print(f"cannot resume {run_dir.name}: {exc}", file=sys.stderr)
            return 1
        # v7: a sweep resumes only on the initiative it started on (a chained
        # child's sweep: while its parent is active), judged on the loaded paths
        # ahead of the re-root below, so that refusal names the sweep's pin. Ahead
        # of every side effect below; `compose_resume` judges the re-rooted paths
        # as a backstop.
        if (conflict := runsetup.sweep_initiative_conflict(state, paths)) is not None:
            print(f"cannot resume {run_dir.name}: {conflict}", file=sys.stderr)
            return 1
    # A chained run's engine works on its child initiative's paths; the gates below
    # judge the loaded (parent's) paths as `run` does, since the tickets preflight
    # classifies a parent and its children itself — except the store refusal, which
    # judges the child's own store (`_store_initiative`), as its launch did. Ahead of
    # every side effect: a config that no longer names the parent refuses here
    # (BmadConfigError).
    run_paths = runs.paths_for_state(paths, state)
    pol = policy_mod.load(_policy_path(project))
    # A worker resumes only as it launched: `_finish_inflight`'s restart arm would
    # otherwise drive its unit in the main checkout. Ahead of every side effect.
    if state.worker_of and (refusal := _worker_isolation_refusal(pol)) is not None:
        print(f"cannot resume {run_dir.name}: {refusal}", file=sys.stderr)
        return 1
    # Resume re-reads config.yaml and policy.toml from disk, so it is a second
    # entrypoint into the same engine and gets the same refusal — a run started
    # before the override was added must not finish its remaining stories through
    # provisioning the preflight would now refuse. The git floor rides along for the
    # same reason: a run started on a supported git can be resumed after a downgrade.
    if (rc := _reject_under_floor_git(paths.project)) is not None:
        return rc
    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    if (rc := _reject_parallel_source(pol, state)) is not None:
        return rc
    # A sweep persists no source; on v7 its store is judged as a tickets run's,
    # as at launch (`_sweep_store_source`), against the topology it recorded.
    store_source = runs.judged_store_source(state, _sweep_store_source(paths, pol))
    if (
        rc := _reject_store_topology(
            project,
            pol,
            store_source,
            recorded=runs.live_store_topology(state, project) or None,
            initiative=_store_initiative(state),
        )
    ) is not None:
        return rc
    # A tickets run re-reads the tree it dispatches from, so the tree's own
    # refusals (script, layout, store, capability) apply on resume as at launch.
    tickets = state.run_type != "sweep" and state.source == worksource.SOURCE_TICKETS
    if tickets and (rc := _check_tickets_preflight(paths, pol)) is not None:
        return rc
    plugin_grants = _launch_plugin_grants(project)  # read ONCE; see the trust gate below
    if not _require_base_skills(
        paths.project,
        pol,
        paths.repo_root,
        plugin_grants,
        workspace_root=paths.workspace_root,
        require_stories=worksource.resumed_traits_for(state.source).stories_primitive,
        require_tickets=tickets,
        review_owed=any(t.salvage_refile_pending for t in state.tasks.values()),
    ):
        return 1
    # A resumed sweep re-dispatches `/bmad-loop-sweep`; a story run never does, so
    # only the sweep arm is gated. Same placement constraint as the gate above:
    # ahead of every journal/pin/stop-request side effect below.
    if state.run_type == "sweep" and not _require_sweep_skill(project, pol):
        return 1
    # #496/#497: the resume's plugin grants, read ONCE and refused against here —
    # the last gate ahead of `Journal(run_dir)` and every pin/pause/pid/state side
    # effect below, because `compose_resume` has no unwind: a plugin the registry
    # build would refuse must not leave a `run-resume` row, a re-stamped pin or a
    # cleared pause behind for a resume that never armed. The engine build still
    # re-judges (the gate); this only moves the refusal ahead of the side effects.
    # ABLATION GUARD: moving this below `Journal(run_dir)` must fail
    # test_resume_refuses_a_mismatched_plugin_before_any_side_effect.
    if (rc := _reject_plugin_trust(paths, pol, plugin_grants)) is not None:
        return rc
    journal = Journal(run_dir, pin=state)
    # Read the outgoing weight BEFORE the re-stamp below replaces it: the
    # session-end entries this run already wrote were weighted at it, so without
    # recording it here they stop being reconstructible from the (now newer)
    # snapshot — the very guarantee #129 exists to provide. Scalars only, never
    # policy keys or values: journal entries are unsanitized at write time, and
    # diagnose scrubs unknown fields with scrub_json, NOT the key-aware
    # _scrub_policy that reduces adapter.env and plugins.settings.
    new_snapshot = pol.to_dict()
    # Resolved once and carried into compose_resume below, so the re-stamped pin
    # describes the bytes this resumed process actually launches (see
    # `_launch_profiles`). A resume mints the same in-memory baseline `cmd_run`
    # does — `_sweep_factory(..., new_digest)` — so the same reasoning applies.
    profiles = _launch_profiles(pol, project)
    new_digest = _trusted_config_digest(pol, project, profiles=profiles)
    # Discard any stop request left over from a prior stopped run — either mode — so
    # the re-armed engine does not consume it at the first item boundary and
    # immediately re-stop. A resume is fresh user intent, which is what makes a
    # request lodged against the previous one stale.
    #
    # Placed here, and not beside write_pid with the rest of the arming, because this
    # branch RETURNS. `_require_base_skills` above used to be this function's last
    # early exit — everything below it ran straight through — so a refusal sited
    # further down leaves persistent side effects behind for a resume that never
    # happened: the `run-resume` journal entry, and the re-stamped integrity pin.
    # The pin is the one that bites. `write_trusted_config_digest` below writes the
    # exact file the NEXT resume reads back as `pinned`, so re-baselining it on a
    # refusal inverts the advisory: it fires on the attempt that stopped and goes
    # silent on the attempt that actually armed an engine. The re-stamp's own
    # justification — that the engine this process is about to arm re-reads the
    # config from there — is false on a path that arms nothing.
    #
    # No earlier than here either: `_launch_profiles` and `_trusted_config_digest`
    # above both raise SystemExit on a bad profile, and clearing ahead of them would
    # destroy the operator's lodged request on a resume that then aborts. This window
    # is the only one past every raise site and ahead of both writes — and it is
    # still before write_pid, the constraint that governs correctness: the moment the
    # pid lands the engine is "live" and a lingering request becomes honorable.
    if runs.clear_graceful_stop(run_dir):
        print(
            f"run {run_dir.name}: discarded a stale stop request before resuming",
            file=sys.stderr,
        )
    elif runs.graceful_stop_requested(run_dir):
        # The clear is never-raise by contract (five callers depend on that), so it
        # answers False for "nothing was pending" and "could not remove it" alike.
        # Re-read to tell them apart: a request that survived the clear would be
        # consumed at the very first item boundary and re-stop the run, and because
        # the print above never fired the operator would see no reason why — then
        # resume again, to the same end.
        print(
            f"run {run_dir.name}: a stale stop request could not be discarded "
            f"({runs.STOP_REQUEST_FILE} is not removable); resuming would stop again "
            "at the first item. Remove it and retry.",
            file=sys.stderr,
        )
        return 1
    # #461 point 4, human-present half. A resume IS a deliberate human choice, so
    # the on-disk config is re-blessed (new_digest is re-stamped below) and the run
    # proceeds — the auto-sweep child is the only path that refuses. But the issue's
    # real complaint is that the change is SILENT, so say it out loud: a session may
    # have rewritten the verify commands / launch binary / plugin allowlist while
    # the operator was away, and `resume` is the moment they can still look.
    # Deliberately no --allow-config-change flag: a refuse-by-default gate here
    # would break resume-to-fix-a-setting, which is a supported workflow.
    #
    # ADVISORY, not a control, and the asymmetry with the gate is deliberate: the
    # auto-sweep refusal in `_sweep_factory` baselines off a digest threaded in
    # MEMORY from launch (see cmd_run/the compose_resume call below), which nothing
    # on disk can reach at all. This one has to survive the pause, so it is read
    # back — and since #498 from the run's out-of-tree state dir rather than from
    # <project>/.bmad-loop/runs/<id>/state.json, which is inside the very tree the
    # digest exists to police. It used to be readable there: a session that
    # rewrote policy.toml could blank the field in the same breath and silence this
    # warning (blank sufficed — the bool() guard reads "" as no prior pin), so the
    # advisory caught the incidental change and never the deliberate one.
    #
    # The legacy fallback, for one release: a run PAUSED under the old code has no
    # file in the state root, and its baseline is in state.json and nowhere else.
    # `None` from the reader means exactly that "no file" — distinct from an empty
    # file, which is a real answer of "no baseline" and must NOT reopen the tree —
    # so the fallback fires only for those runs, and the re-stamp below migrates
    # them on this very resume. Empty either way keeps its meaning: no prior pin,
    # no warning.
    #
    # A `None` that is a read FAULT rather than absence (DW-467) takes the same
    # fallback — the decision is unchanged — but not silently: the fallback is the
    # session-writable copy, so a planted FIFO or garbage bytes at the out-of-tree
    # path would otherwise quietly hand the comparison back to the tree it polices.
    # Printed ahead of the fallback's own verdict, so an operator who sees no
    # config-change warning below knows what that silence was measured against.
    pinned = _pinned_config_digest(
        project,
        run_dir.name,
        state.trusted_config_digest,
        consequence="a changed-config warning may be missing below",
    )
    security_config_changed = bool(pinned) and new_digest != pinned
    # The recorded code root against the one THIS process just loaded. Resume
    # re-reads config.yaml, so a `repo_root:` key added, changed or removed while the
    # run was paused re-points the engine at a different git tree — `compose_resume`
    # below builds the Workspace off `paths`, not off state.json. The persisted
    # mirror is what `runs.rearm_escalation` reads back OUT OF PROCESS
    # (`RunState.code_root`), so leaving it at its launch value makes the two readers
    # disagree exactly when the config moved: `resolve` would advance the attempt
    # baseline in the old tree while the resumed engine resets and measures in the
    # new one. Re-stamped below, with the snapshot and the digest.
    #
    # An exact string compare, deliberately, with no canonicalization: both sides are
    # `str(paths.repo_root)` off `bmadconfig.load_paths`, which resolves every member
    # or raises, so they are spelled the same way whenever they name the same tree.
    # The `bool(state.repo_root)` guard is what keeps a legacy state.json — written
    # before the field existed, and read back as "" — out of the comparison: it is a
    # missing value, not a divergent one, and the re-stamp migrates it silently.
    #
    # `code_root_restamp_pending` is deliberately NOT part of this compare. That marker
    # is a RECORD DEBT — a move `runs.restamp_code_root` already persisted whose
    # `rearm-code-root-restamped` record never landed — and not a move of its own: the
    # mirror it left behind already agrees with config, which is precisely why the
    # compare reads "no move". Counting it as one made resume warn that "the code root
    # has changed since this run started" on a resume whose tree IS the tree the run
    # started in, and discharged the owed record with a `run-resume` boolean that
    # carries no root at all — so an operator who edited `repo_root:` between the failed
    # append and the resume had the owed A→B row answered by a row describing a
    # different move, unreconstructable after the fact. The debt is discharged just
    # below, on its own line, under the root the marker still names.
    code_root_changed = bool(state.repo_root) and state.repo_root != str(paths.repo_root)
    fields: dict[str, object] = {
        # Scalars only, per the note above: a bool records THAT the pinned surface
        # moved without journaling a command, a binary path or a plugin name.
        "security_config_changed": security_config_changed,
        # Same treatment, same reason: a bool, never either path. `diagnose` renders
        # the split as a presence flag for exactly this reason (`repo_root_diverges`).
        "code_root_changed": code_root_changed,
        "was_paused": state.paused_reason,
        "cache_read_weight": pol.limits.cache_read_weight,
        # Compare JSON-normalized, the way save_state persists it: to_dict()
        # returns TUPLES (verify.commands, extra_args, plugins.enabled) where the
        # reloaded snapshot has lists, so a plain != reports "changed" on every
        # resume — including one where policy.toml was never touched.
        "policy_changed": bool(state.policy_snapshot)
        and json.dumps(new_snapshot, sort_keys=True)
        != json.dumps(state.policy_snapshot, sort_keys=True),
    }
    prior_weight = state.cache_read_weight()
    if prior_weight != pol.limits.cache_read_weight:
        fields["cache_read_weight_was"] = prior_weight
    # Discharge an OWED record FIRST — before the `run-resume` row, before the pin
    # re-baseline below, and before `state.repo_root` is overwritten. The twin of
    # `runs.restamp_code_root`'s own discharge, same shape and same field names, and
    # the same at-least-once bargain: this is the first fallible write of the resume
    # past the identity reconcile above (whose rows are informational and re-recorded
    # on a retry), so an append that raises here leaves pin and run state intact — no
    # resume row to duplicate, no re-baselined pin to silence the host-exec advisory
    # on the retry, and a root and marker still exactly as the retry needs them.
    # First also puts it in
    # chronological order: the owed move pre-dates this resume, so its row must
    # pre-date the `run-resume` row too, the way the twin appends it. The marker is a
    # bare bool, so `state.repo_root` here — still the pre-overwrite value — is the
    # only surviving description of the root the unlanded record was owed for; once
    # the re-stamp below re-points it, that record can never be reconstructed. The one
    # residual is the twin's: a `save_state` that fails after a successful append
    # costs a duplicate — but TRUE — record on the retry, and a duplicate is
    # recoverable from the journal where a missing or a false record is not.
    # DW-446: reconcile the mint-time root identities — past every refusal above,
    # and ahead of this resume's FIRST journal row, because `journal` is pinned to
    # this `state` and reads `run_dir_identity` live per append: reconciled any
    # later, the rows above it would be written through a missing record (one
    # `journal-unpinned` notice) or a renumbered device. A state.json written before
    # the records existed records them (one `root-identity-recorded` per record); a
    # record whose root still lstats as a real directory with the same inode but a
    # renumbered `st_dev` (a reboot or remount) is re-bound (one
    # `root-identity-rebound`). An inode mismatch is never re-recorded — its pinned
    # writes keep refusing. Persisted by the `save_state` below, so a resume that
    # fails after this point can leave one informational `root-identity-*` row whose
    # record lands only with a later `save_state`; the retry records it again. That
    # is at-least-once, the same bargain the `run-resume` row already makes.
    runs.reconcile_root_identities(state, run_dir, journal, project)
    if state.code_root_restamp_pending:
        journal.append(
            "rearm-code-root-restamped",
            repo=state.repo_root,
            code_root_changed=True,
        )
    journal.append("run-resume", **fields)
    if security_config_changed:
        # STATIC category names — the ones config_digest covers. A single sha256
        # cannot say which of them moved, and naming the actual old/new values is
        # exactly what this must not do (the mutation is attacker-controlled text
        # headed for an operator's terminal).
        print(
            f"warning: run {run_dir.name}: the host-exec config pinned at launch has"
            " changed — one or more of: verify commands, launch binary/args/env,"
            " plugin allowlist. Resuming trusts the config now on disk; re-read"
            " .bmad-loop/policy.toml and .bmad-loop/profiles/ first if you did not"
            " make that edit.",
            file=sys.stderr,
        )
    if code_root_changed:
        # Loud, because the re-stamp below is not a repair: every sha this run already
        # recorded — each task's `baseline_commit`, its preserve refs, its unit
        # branches — names an object in the PREVIOUS tree, and nothing here can move
        # them. The re-stamp only stops the two readers from disagreeing about which
        # tree the run is in from here on; whether the new tree can honor those shas
        # is the operator's call, and this is the moment they can still make it.
        print(
            f"warning: run {run_dir.name}: the code root in the BMAD config has"
            " changed since this run started — the resumed engine works in the tree"
            " configured now, while the baselines, preserve refs and branches this run"
            " already recorded name objects in the previous one. Restore the previous"
            " `repo_root` value if you did not intend the move.",
            file=sys.stderr,
        )
    # Re-stamp: the snapshot must describe the policy THIS process enforces, for
    # its whole lifetime (Policy is loaded once here and frozen — the engine never
    # re-reads policy.toml). Enforcement already reads the reloaded `pol` (the
    # per-story budget in Engine._finish_commit, every SessionSpec), so leaving
    # the launch-time snapshot in place made every display — status, the TUI, the
    # run summary, the diagnose bundle — report a weight the budget was not using,
    # silently up to 10x off at the legal extremes (#189).
    # Deliberately NOT re-derived from the new policy: state.source/spec_folder/
    # run_type/epic_filter/target_branch stay pinned at launch (see RunState), so
    # a policy edit mid-run cannot switch a live run's mode or scope. The snapshot
    # can therefore disagree with those fields; that is correct, not a bug.
    state.policy_snapshot = new_snapshot
    # Re-baseline the integrity pin for the same reason and at the same moment: a
    # human typed `resume`, which re-blesses the config on disk, and the engine
    # this process is about to arm re-reads it from there. Leaving the launch
    # digest would make every auto-sweep after a legitimate resume-to-fix-a-setting
    # refuse — and would make the warning above fire forever, on every later resume.
    #
    # This is also the migration for a run paused under the old code: it read its
    # baseline out of state.json above, and from here on it has a file in the state
    # root, so the in-tree copy stops deciding anything for it.
    runs.write_trusted_config_digest(project, run_dir.name, new_digest)
    # The grant set is re-blessed in the same breath: the parallel workers this
    # resume spawns compare the store against it (`_launch_worker_run`).
    from .plugins.grants import grants_digest

    runs.write_trusted_grants_digest(project, run_dir.name, grants_digest(plugin_grants))
    # ...and the in-tree secondary is re-stamped in the same breath, for the same
    # reason it is written at launch: the state root is keyed by the project's
    # RESOLVED PATH (`runs.project_tag`), so moving or renaming the project — a
    # documented operation, docs/reference/run-state.md states the GC half of it — keys the run
    # somewhere new and the file above becomes unreachable. Leaving only that copy
    # made a move silently retire the pin, and the advisory this whole guard exists
    # to raise never fired again. Writing both keeps the warning alive across a move
    # without making this copy authoritative: the reader prefers the out-of-tree
    # file whenever it exists, so a session that rewrites this one is still ignored
    # (which is #498, and its test still holds). Same for a changed
    # BMAD_LOOP_STATE_DIR. Tampering that removes the out-of-tree file is a
    # different problem with no fix at equal privilege — #571.
    state.trusted_config_digest = new_digest
    # ...and the code root, for the same reason and at the same moment: this process
    # arms an engine against `paths.repo_root` (compose_resume -> Workspace), so that
    # is the tree `runs.rearm_escalation` must read back. Unconditional, so it also
    # migrates a pre-field state.json onto the root it was already using.
    state.repo_root = str(paths.repo_root)
    # The debt the marker carried was discharged on its own line above, under its own
    # root, ahead of the `run-resume` row — a `run-resume` boolean, which names no
    # root, can no longer stand in for it. Unconditional, and on the same write that
    # persists the resume: a separate write could land without the append and leave
    # the run owing a record it has already written, or clear the marker for a record
    # that never landed.
    state.code_root_restamp_pending = False
    # The one-resume `--accept-baseline` latch (DW-371): overwritten, never merged,
    # and only here — past every refusal above — on the write that persists this
    # resume, so a refused resume cannot arm it and a plain one always clears it.
    state.accept_baseline = accept_baseline
    # A tickets run paused for a refined ticket's story-file approval: this resume
    # is that approval, recorded while the pause still names the ticket and past
    # every refusal above, so a refused resume approves nothing.
    approved = tickets_source.approve_paused_story_file(state)
    if approved is not None:
        journal.append("ticket-story-approved", ref=approved)
    # Likewise a tickets run paused for an epic's closure: this resume answers that
    # pause, so the engine acknowledges the closure instead of pausing for it again.
    tickets_source.resume_epic_closure(state)
    # What clear_pause() is about to clear, so _resume_paused_run can put it back
    # if the resume fails before its engine starts (see _restore_aborted_resume).
    pause = state.pause_snapshot()
    state.clear_pause()
    runs.write_pid(run_dir)
    # Persist before the engine starts: status, the TUI and diagnose only ever
    # read state.json, and Engine._save() may not fire for minutes. write_pid
    # runs FIRST so no observer catches a window of "not paused + dead pid",
    # which runs.discover_runs classifies as INTERRUPTED.
    save_state(run_dir, state)
    # The adapter build + engine selection (sweep vs stories vs plain, from
    # persisted state) lives in runsetup; the re-stamp/pid/save bookkeeping above
    # stays here because its ordering is load-bearing. Engine/StoriesEngine/
    # SweepEngine and _make_adapters are handed in from this module's namespace so
    # the test suite's `monkeypatch.setattr(cli, "SweepEngine"/"Engine"/..., ...)`
    # still applies.
    return (
        run_paths,
        state,
        pol,
        journal,
        new_digest,
        profiles,
        sweep_options,
        plugin_grants,
        pause,
        paths,
    )


class _CtlLaunch:
    """A TUI-launched resume/resolve in flight (`--ctl-launch`, see
    `_drive_ctl_launch`): whether it has accepted its run yet, and the lines it
    wrote to stderr before that — the refusal, when it exits before accepting.
    Every line, not the last: a gate prints its `FAIL:` lines and then a generic
    hint. A pass-through for every other stream attribute."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self.accepted = False
        self.lines: list[str] = []

    def write(self, text: str) -> int:
        if not self.accepted:
            # ponytail: capped so a chatty refusal cannot bloat the journal entry;
            # one huge line is bounded by `_CTL_REFUSAL_MAX_CHARS` instead.
            self.lines.extend(line.strip() for line in text.splitlines() if line.strip())
            del self.lines[:-20]
        return self._stream.write(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# ponytail: process-wide, which is what the flag is — one command per process.
_ctl_launch: _CtlLaunch | None = None

# Whether this process was started with the hidden `--ctl-launch`: the launcher's
# word that it minted the window this process runs in (`tui.launch.start_detached`,
# for every kind it starts, a `run` included). Set by `main` from the parsed flag
# for the command's lifetime. Unlike `_ctl_launch`, which only a resume/resolve
# sets and which tracks its acceptance, it reaches every command, so a chain's
# window claims read it whichever command drives the chain.
_ctl_minted = False

# The most of a refused launch's reason one journal entry keeps: the line trim
# bounds the count, not a line (a validator echoing one huge policy scalar), and
# an exception's message skips it.
_CTL_REFUSAL_MAX_CHARS = 4000


def _claim_ctl_window(
    project: Path,
    run_dir: Path,
    state: RunState,
    *,
    renamed: bool = False,
    launched: bool | None = None,
) -> None:
    """Publish the control window this process runs in as the run's, once this
    process has accepted the run (`tui.launch.claim_ctl_window`). The caller holds
    the run's state lock and has just found no live engine under it (#920).

    ``renamed`` claims it for the next run of a parent-initiative chain
    (:func:`_drive_initiative_chain`), whose window still carries the name of the
    run before: the window is renamed for this run first
    (`tui.launch.claim_renamed_ctl_window`). That leaves the launch's accepted
    flag alone: it is the launched command's acceptance of its own run, settled
    before any chain switch.

    ``launched`` is the claim's word that the TUI minted this window
    (`tui.launch.claim_ctl_window`). The chain passes ``_ctl_minted``, the parsed
    ``--ctl-launch``, since a launched ``run`` sets no ``_ctl_launch``; None reads
    it off ``_ctl_launch``, which a resume/resolve sets exactly when it was given
    the flag (:func:`_drive_ctl_launch`).

    A claim that did not land is journaled as well as printed: a TUI-launched
    resume prints into a detached window nobody is looking at, while the
    journal is the run's durable record, written through a journal pinned to the
    run's ``state``.

    Never raises: the caller has already published this process's pid and the
    resumed state, so a fault here (a backend that cannot be selected, a record
    or journal write that fails) must not abort a resume past that point. It is
    said instead."""
    from .adapters.multiplexer import MultiplexerError
    from .tui import launch  # import-safe: launch.py has no textual imports

    ctl = _ctl_launch
    if ctl is not None and not renamed:
        ctl.accepted = True
    if launched is None:
        launched = ctl is not None
    claim = launch.claim_renamed_ctl_window if renamed else launch.claim_ctl_window
    try:
        warning = claim(project, run_dir.name, launched=launched)
    except (MultiplexerError, OSError) as exc:
        warning = f"could not record this window as run {run_dir.name}'s control window: {exc}"
    if warning is not None:
        _report_ctl_window_fault(run_dir, warning, state)


def _report_ctl_window_fault(run_dir: Path, warning: str, state: RunState) -> None:
    """Print a control-window record fault and journal it as
    `ctl-window-claim-failed`. Never raises."""
    print(f"warning: {warning}", file=sys.stderr)
    try:
        Journal(run_dir, pin=state).append("ctl-window-claim-failed", error=warning)
    except OSError as exc:
        print(f"warning: could not journal it: {exc}", file=sys.stderr)


def _drive_ctl_launch(args: argparse.Namespace) -> int:
    """Run a TUI-launched resume/resolve, and journal it when it exits non-zero
    before accepting the run (#925). Such a child refuses into a detached window
    nobody is watching, and leaves the record with an older window, so without
    this its refusal is on no durable record. Acceptance is `_claim_ctl_window`,
    the point every drive path passes under the run's state lock; a child that
    accepted and then failed is the run's own story, already journaled."""
    global _ctl_launch
    ctl = _ctl_launch = _CtlLaunch(sys.stderr)
    rc: int = ExitCode.FAILURE
    try:
        with contextlib.redirect_stderr(ctl):
            rc = args.func(args)
    except BaseException as e:
        ctl.lines.append(str(e) or type(e).__name__)
        raise
    finally:
        _ctl_launch = None
        if rc != ExitCode.OK and not ctl.accepted:
            _journal_unaccepted_launch(args, "; ".join(ctl.lines) or f"exit {rc}")
    return rc


def _journal_unaccepted_launch(args: argparse.Namespace, reason: str) -> None:
    """Journal why a TUI-launched child did not drive its run, under the run's
    state lock and only into a run that still exists (cleanup removes one under
    the same hold). Best-effort, and loudly so: the child is already exiting.

    Re-resolved through `resolve_run_dir`, which never recomposes a ref that
    could escape the runs dir (a command can refuse its ref before normalizing
    `args.run_id`), and kept only on an exact-name hit: the command normalized
    `args.run_id` to the run it resolved, and a removed run's id would otherwise
    fall back to a suffix match and journal into another run.

    The resolve sits inside the guard too: this runs in `_drive_ctl_launch`'s
    `finally`, so a raise from it would replace the child's own exception or
    return code. A `RunRefError` is said like any other fault, never read as
    absence: an incomplete run listing raises one for a run that is still
    there, and a silent return would strand the refusal again. A partial match is
    said too: it is not journaled into, so the refusal is on no record. So is a run
    cleanup removed between the resolve and the lock.

    The reason is cut to `_CTL_REFUSAL_MAX_CHARS`, so a huge refusal cannot bloat
    every failed resume's journal row."""
    # A finished-run reverify switches this process to the replay run it
    # minted (`_resolve_reverify_finished`); a refusal after that is the replay
    # run's, not the finished run's.
    run_id = getattr(args, "ctl_launch_run_id", None) or args.run_id
    if len(reason) > _CTL_REFUSAL_MAX_CHARS:
        cut = len(reason) - _CTL_REFUSAL_MAX_CHARS
        reason = f"{reason[:_CTL_REFUSAL_MAX_CHARS]}… [{cut} more chars cut]"
    try:
        run_dir = runs.resolve_run_dir(_project(args), run_id)
        if run_dir.name != run_id:
            # a partial match, not the run this command resolved
            print(
                f"warning: could not journal this refused launch: run {run_id!r} "
                f"is gone; its id only matches run {run_dir.name!r}",
                file=sys.stderr,
            )
            return
        with state_lock(run_dir):
            if not runs.is_run(run_dir):
                # cleanup removed it after the resolve: said, never recreated
                print(
                    f"warning: could not journal this refused launch: run {run_id!r} "
                    "was removed before its journal could be written",
                    file=sys.stderr,
                )
                return
            # Read under the same hold, for the pin. A state that cannot be read
            # may BE the refusal (resume and resolve both load it first), so it
            # never costs the row: the append goes confined but unpinned, and
            # the row names the read fault.
            state: RunState | None = None
            unread = ""
            try:
                state = load_state(run_dir)
            except (OSError, ValueError, KeyError, TypeError) as e:
                unread = f" (its state.json could not be read for the journal pin: {e})"
            Journal(run_dir, pin=state).append(
                "ctl-window-claim-failed",
                error=f"a TUI-launched {args.command} exited before driving the run: "
                f"{reason} — the run's control-window record still names the window "
                f"of the launch before it{unread}",
            )
    except Exception as e:
        print(f"warning: could not journal this refused launch: {e}", file=sys.stderr)


def _unresumable_source(state: RunState) -> str | None:
    """Why this version cannot drive a story run's persisted source, or None: one a
    newer bmad-loop persisted, or a registered source whose runs land later. A
    sweep's `source` is its launch default and never selects its engine."""
    if state.run_type == "sweep":
        return None
    try:
        if not worksource.resumable_traits_for(state.source).runnable:
            worksource.refuse_unrunnable(state.source)
    except (worksource.UnknownSource, worksource.SourceNotRunnable) as e:
        return str(e)
    return None


def _resume_paused_run(
    project: Path,
    run_dir: Path,
    *,
    accept_baseline: bool = False,
    expect: Callable[[RunState], str | None] | None = None,
    on_accepted: Callable[[], None] | None = None,
) -> int:
    """Resume a paused/interrupted run without holding its lock across execution.

    Also resolve's re-arm path, which never passes ``accept_baseline`` — its re-arm
    (`runs.rearm_escalation`) already advances the baseline to HEAD. Every path
    that drives a recorded run's engine comes through here, so a chained child
    resumed to finished continues its parent's chain here
    (:func:`_drive_initiative_chain`). ``expect`` binds the resume to the pause its
    caller confirmed: read under the lock that clears the pause, it answers a refusal
    (exit 1, nothing written) or None to go on. ``on_accepted`` runs once this process
    has accepted the run (pid and resumed state published, the lock released), before
    the engine is built: a caller that hands the terminal back does it there, so a
    refusal is still printed to the operator who asked. A callback that raises
    aborts the resume like a failed adapter build: the cleared pause is restored."""
    with state_lock(run_dir):
        # Cleanup removes the run under this same hold. A resume that resolved the
        # path before cleanup won must not let Journal/save_state recreate it after
        # its wait ends.
        if not runs.is_run(run_dir):
            print(f"no such run: {run_dir.name}", file=sys.stderr)
            return 1
        # Repeat the command's liveness decision after exclusion.  A concurrent
        # resume publishes its pid under this same hold, so the waiter refuses
        # instead of reloading the predecessor's old paused state and double-driving.
        if runs.engine_liveness(run_dir) == "alive":
            print(
                f"run {run_dir.name} is still live — resuming would double-drive it; stop it first",
                file=sys.stderr,
            )
            return 1
        if expect is not None and (refusal := expect(load_state(run_dir))) is not None:
            print(refusal, file=sys.stderr)
            return 1
        prepared = _prepare_resume_locked(project, run_dir, accept_baseline=accept_baseline)
        if isinstance(prepared, int):
            return prepared
        (
            paths,
            state,
            pol,
            journal,
            new_digest,
            profiles,
            sweep_options,
            plugin_grants,
            pause,
            loaded_paths,
        ) = prepared
        _claim_ctl_window(project, run_dir, state)

    # Adapter construction and the engine lifetime are deliberately outside the
    # state hold.  The pid/state publication above makes a rival control command
    # observe this process as live while these unbounded operations proceed.
    try:
        # inside the restore guard: the pause is already cleared and published, so
        # a callback that raises (a print to a strict-encoding stdout) must put it back
        if on_accepted is not None:
            on_accepted()
        composed = runsetup.compose_resume(
            project=project,
            paths=paths,
            run_dir=run_dir,
            state=state,
            policy=pol,
            journal=journal,
            # a chained child's run-end sweep works the child's ledger (`paths` are
            # re-rooted on it) and pins the parent
            sweep_factory=_sweep_factory(
                project,
                paths,
                new_digest,
                plugin_grants=plugin_grants,
                parent_initiative=state.parent_initiative,
            ),
            make_adapters=_make_adapters,
            engine_cls=Engine,
            stories_engine_cls=StoriesEngine,
            tickets_engine_cls=TicketsEngine,
            sweep_engine_cls=SweepEngine,
            profiles=profiles,
            sweep_options=sweep_options,
            plugin_grants=plugin_grants,
        )
        resumed_roles = (
            ("triage", "dev", "review")
            if state.run_type == "sweep"
            else worksource.launch_roles(
                worksource.resumed_traits_for(state.source).name, pol.gates.retrospective
            )
        )
        _warn_bypass_dropped(
            pol, project, resumed_roles, profiles=profiles, journal=composed.journal
        )
        _warn_hook_relay_unregistered(
            pol,
            loaded_paths.project,
            resumed_roles,
            profiles=profiles,
            journal=composed.journal,
            after_silent_pause=(pause.paused_reason or "").startswith(HOOK_CHANNEL_SILENT_PREFIX),
        )
    except BaseException as e:
        # make_adapters raises SystemExit for every refusal; anything escaping
        # before the engine starts must not strand the pause cleared above. A
        # restore that fails is reported, never raised: the resume's own failure
        # is the one the operator has to act on.
        try:
            _restore_aborted_resume(run_dir, journal, pause, e)
        except Exception as restore_error:
            print(
                f"warning: run {run_dir.name}: could not restore the pause this resume"
                f" cleared ({type(restore_error).__name__}); the run is left unpaused",
                file=sys.stderr,
            )
        raise
    summary = composed.engine.run()
    print(summary.render())
    if summary.crashed and sweep_options is not None and sweep_options.only_ids is not None:
        return ExitCode.FAILURE
    # A chained child resumed to finished goes on to its parent's next child, as
    # after `run`; `loaded_paths` are the parent's, which `paths` were re-rooted from.
    return _drive_initiative_chain(project, loaded_paths, pol, composed)


def _restore_aborted_resume(
    run_dir: Path, journal: Journal, pause: PauseSnapshot, error: BaseException
) -> None:
    """Put back the pause a resume cleared when it fails before its engine starts.

    `_prepare_resume_locked` clears the pause fields and saves before the adapters
    are built, and only the engine writes them back (on its `RunPaused`). An
    adapter build that raises — `make_adapters` turns every refusal into a
    `SystemExit` — therefore stranded a run paused at an escalation with no
    pause stage and its story still escalated (#958). Restoring exactly the fields `clear_pause()` cleared returns the run to the
    pause it was in.

    Only when nothing moved in between: the run still exists, has not finished,
    and carries no pause of its own (a concurrent re-pause wins). Through
    resolve's re-arm the escalated task is already PENDING, so the restored pause
    plus a plain `resume` re-drives it. The journal row names the exception class
    only: its text can carry profile or adapter content (see `run-resume`)."""
    with state_lock(run_dir):
        if not runs.is_run(run_dir):
            return
        fresh = load_state(run_dir)
        if fresh.finished or fresh.paused_reason is not None:
            return
        fresh.restore_pause(pause)
        save_state(run_dir, fresh)
        journal.append("resume-aborted", error=type(error).__name__)


def cmd_resume(args: argparse.Namespace) -> int:
    project = _project(args)
    try:
        run_dir = runs.resolve_run_dir(project, args.run_id)
    except runs.RunRefError as e:
        print(str(e), file=sys.stderr)
        return 1
    args.run_id = run_dir.name  # normalize so messages show the full id
    # Gate here, NOT in _resume_paused_run: that helper is also resolve's re-arm
    # path, which is already gated at resolve entry. A provably-live engine blocks
    # outright (the TUI warns in its confirm modal instead; the CLI has no confirm
    # step). 'unknown' warns but proceeds: resume is the recovery path that
    # rewrites engine.pid, so it must stay usable when liveness is unverifiable.
    live = runs.engine_liveness(run_dir)
    if live == "alive":
        print(
            f"run {args.run_id} is still live — resuming would double-drive it; stop it first",
            file=sys.stderr,
        )
        return 1
    if live == "unknown":
        print(
            f"run {args.run_id}: engine may still be live (unverifiable pid) — "
            "resuming could double-drive this run",
            file=sys.stderr,
        )
    # DW-204: sweep runs only, for a ledger that cannot currently be read — bytes
    # that do not decode, or (since DW-234) a read the OS refused; each names its
    # own repair (see the helper). Gated HERE and not in `_resume_paused_run`, for
    # the same reason the liveness block above is:
    # that helper is also resolve's re-arm path, which has already run its
    # interactive session and re-armed the escalation by the time it is reached, so
    # a refusal there would be a refusal after the side effects. Deliberately AFTER
    # the 'unknown' warning, so the recovery warning still prints; the live-engine
    # refusal above still wins outright and never probes the ledger.
    #
    # The probe lives in `runs` because two more entry points take it at their own
    # entries for that same reason (DW-229/DW-230): `cmd_resolve` below, and the
    # TUI's `_do_rearm`. One implementation, so the three cannot drift.
    if (refusal := runs.unreadable_sweep_ledger(project, run_dir)) is not None:
        print(refusal, file=sys.stderr)
        return ExitCode.FAILURE
    # A story still escalated is skipped and re-paused on (DW-386), and a resume
    # that ends early leaves it escalated behind a run that reads as not paused
    # (#958) — so name it, and the resolve that clears it. A warning, never a
    # refusal, and HERE rather than in `_resume_paused_run` for the reason the
    # gates above give: resolve's re-arm reaches that helper with the story already
    # re-armed. An unreadable state skips the warning; the resume below reports it.
    try:
        skipped = resume_skipped_escalation_keys(load_state(run_dir))
    except (OSError, KeyError, ValueError):
        skipped = []
    for key in skipped:
        print(
            f"warning: run {args.run_id}: story '{key}' is still escalated — resume skips "
            f"it; resolve it with bmad-loop resolve {args.run_id}",
            file=sys.stderr,
        )
    # No `verify.worktree_clean` gate here, unlike cmd_run / cmd_sweep — on purpose
    # (DW-360). Those gates prove a run LAUNCHES from a clean tree; resume continues
    # a run that already passed one. A dirty tree at resume is often the
    # sanctioned recovery itself: when a CRITICAL resolution's `redrive_base_ref`
    # is `HEAD`, the operator re-applies the corrected spec in the main checkout
    # UNCOMMITTED, because the re-drive reads that working tree as-is (see the
    # bmad-loop-resolve skill). A clean-tree gate would refuse exactly that resume.
    # Anything else the operator changed while the run sat paused is theirs to
    # commit or stash first.
    return _resume_paused_run(
        project, run_dir, accept_baseline=bool(getattr(args, "accept_baseline", False))
    )


def _confirm(question: str) -> bool:
    try:
        ans = input(f"{question} [y/N] ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


def _resolve_restore_patch(
    project: Path,
    run_dir: Path,
    story_key: str,
    args: argparse.Namespace,
    pol,
    state,
    task,
) -> tuple[str | None, str | None]:
    """Determine the intent-gap patch-restore latch (BMAD-METHOD #2564) for a re-arm.

    Precedence: the explicit ``--restore-patch`` flag (hand-driven recovery) wins;
    otherwise, on the interactive path, the resolve agent may have recorded a
    ``restore_patch`` field in resolution.json. The flag path is fully knowable
    before the interactive session, so cmd_resolve validates it FIRST and only
    falls back here post-session for the resolution.json read. Returns
    ``(latch, error)``: a validated absolute patch path to latch (None = ordinary
    from-scratch re-drive), or an error string when a supplied path is missing /
    outside the trusted roots, the run can't restore in place, or the restore
    input itself is corrupt (unreadable resolution.json, empty/non-string value)
    — the caller aborts strictly rather than silently re-driving from scratch
    when a restore was (or may have been) asked for.

    The run-state preconditions come from ``runs.validate_restore_latch``, shared
    verbatim with ``runs.rearm_escalation``; only the CLI-side halves live here —
    path resolution against ``--project`` and trusted-roots containment, which need
    the loaded bmad config."""
    raw = getattr(args, "restore_patch", None)
    if raw is not None and not raw.strip():
        # `--restore-patch ""` is a classic unset-shell-var slip. Treating it as
        # "no restore" would silently re-drive from scratch (and even mask a
        # restore the resolve agent recorded) — and a re-arm consumes the
        # escalation, so the dropped decision would be unrecoverable.
        return None, (
            "--restore-patch got an empty path (unset shell variable?) — pass the "
            "saved patch path, or drop the flag entirely for a from-scratch re-drive"
        )
    if raw is None and args.interactive:
        try:
            doc = resolve.read_resolution(run_dir, story_key)
        except resolve.ResolutionError as e:
            return None, (
                f"{e} — the recorded resolution (and any restore_patch decision in "
                "it) cannot be read; fix or delete the file, or re-run with "
                "--no-interactive [--restore-patch <path>] to decide by hand"
            )
        val = None if doc is None else doc.get("restore_patch")
        if val is not None:
            # the schema says omit the field for an ordinary resolution; an empty
            # or non-string value is a corrupted recorded decision, not "none"
            if not isinstance(val, str) or not val.strip():
                return None, (
                    f"resolution.json for {story_key} carries an invalid "
                    f"restore_patch value {val!r} — expected a non-empty path (or "
                    "the field omitted); fix the file, or re-run with "
                    "--no-interactive [--restore-patch <path>] to decide by hand"
                )
            raw = val
    if not raw:
        return None, None
    # The state-side preconditions (sentinel wedge, spec-less escalation, worktree
    # isolation) are the same set rearm_escalation enforces — run them here so an
    # unhonorable restore aborts BEFORE the interactive resolve session rather than
    # after. The live policy's isolation mode is the one input run state can't
    # carry, so pass it: a policy edit between escalation and resolve can't skew
    # the guard.
    err = runs.validate_restore_latch(
        state, task, story_key, worktree_isolation=pol.unit_isolation == "worktree"
    )
    if err is not None:
        return None, err
    # `.resolve()` on top of the shared normalizer: this is the one consumer that
    # feeds a containment check (spec_within_roots), which needs `..`/symlinks
    # collapsed. The resolved absolute path is what gets latched, so this stays a
    # bare `.resolve()` rather than `resolve_or_lexical`: a degraded, non-canonical
    # answer here could pass containment on the wrong directory.
    try:
        patch = verify.resolve_restore_path(raw, project).resolve()
    except (OSError, RuntimeError, ValueError) as e:
        return None, (
            f"cannot canonicalize the restore patch path {raw!r}: {e} — whether it "
            "lies inside or outside the project tree cannot be determined, so the "
            "restore cannot be latched. Run `bmad-loop validate` for what this host "
            "is doing."
        )
    # Same trusted-roots shape as the frontmatter reconcile's spec_within_roots:
    # bmad-build-auto saves the patch under implementation_artifacts, and artifact
    # dirs configured OUTSIDE the project tree are a supported layout — a bare
    # is_relative_to(project) check would reject every legitimate restore there.
    tickets = state.source == worksource.SOURCE_TICKETS
    try:
        paths = runs.paths_for_state(bmadconfig.load_paths(project, want_tickets=tickets), state)
    except bmadconfig.BmadConfigError as e:
        return None, f"cannot validate the restore patch path against the project config: {e}"
    # tickets mode: an earlier re-arm moved the plan's intent-gap patch to the run dir
    # (`runs.evacuated_patch_path`), so a later cycle naming the original latches the
    # moved copy, and that copy is trusted by its own location.
    evacuated = runs.evacuated_patch_path(run_dir, story_key).resolve()
    if tickets and not patch.exists() and task.spec_file:
        plan = runs.live_spec_path(task, state, project)
        if patch == runs.plan_patch_path(plan).resolve() and evacuated.is_file():
            patch = evacuated
    if tickets and patch == evacuated and patch.is_file():
        return str(patch), None
    if not patch.is_file() or not verify.spec_within_roots(patch, paths):
        return None, (
            f"restore patch {raw!r} is not a file under the project or its "
            "configured artifact roots — refusing to re-arm (fix the path, or "
            "re-run without a restore to re-drive from scratch)"
        )
    return str(patch), None


def _echo_rearm_events(run_dir: Path, before: list[dict[str, Any]] | None) -> None:
    """Surface the events a just-completed re-arm journaled: the residue of the restore
    attempt it abandoned — the `stale-restore-*` records AND `rearm-commits-probe-failed`,
    all written by `runs._stale_restore_residue` — and the `rearm-*` records the status
    flip, the advance and the re-stamp write. Split by PRODUCER, not on the prefix,
    because the prefix does not partition them: the commits probe's failure record is
    spelled `rearm-*` for the re-arm it degrades, not for the abandoned restore it
    measures. The commits pair is what the human must act on — nothing else will tell
    them — and it takes both, because `stale-restore-commits` is written only when the
    probe ANSWERED: without its twin, that record's absence reads as "clean" whether or
    not anyone could tell.

    Named for the re-arm, not for the stale restore: it began as a `stale-restore-*`
    echo and now carries the baseline family too, so a name from the narrower era
    would send the next re-arm record somewhere else.

    Routing lives in `runs.rearm_event_notice`, not here, because the TUI re-arms
    through the same journal and used to carry its own divergent copy of this chain —
    it surfaced three of the kinds and silently dropped the rest. One table, two
    renderings: this one appends the `next_step` imperative, the TUI omits it because
    it resumes in the same gesture.

    The baseline records are echoed because a failed advance means the re-drive
    rebuilds against the tree as it stood BEFORE the resolve, and the re-stamp then
    deliberately refuses to write a sha it did not earn. All of it is warn-only by
    contract (a project that is not a repo must not fail re-arm), so without an echo
    the whole degrade is journal-only — the invisibility #640(b) exists to end, not to
    relocate.

    This is abort-only diagnostic recovery: a raised call has no authoritative outcome,
    so the journal is the only place to recover records that were appended before the
    abort. It deliberately does not infer a resume hold for a call that did not succeed."""
    after = runs.journal_entries_or_none(run_dir)
    if before is None or after is None:
        # Either end of the diff is unreadable, so there is no trustworthy "new since
        # the re-arm" window. Skip rather than guess: this runs from a `finally`, and a
        # raise here would replace the `RearmError` the operator needs, while treating a
        # failed read as "no entries seen" would replay the whole journal as new. The
        return
    for entry in after[len(before) :]:
        notice = runs.rearm_event_notice(entry)
        if notice is None:
            continue
        severity, message, next_step = notice
        tail = f"; {next_step}" if next_step else ""
        print(f"{severity}: {message}{tail}", file=sys.stderr)


def _echo_rearm_notices(notices: tuple[runs.RearmNotice, ...]) -> None:
    """Render a successful re-arm's authoritative notices in append order."""
    for notice in notices:
        tail = f"; {notice.next_step}" if notice.next_step else ""
        print(f"{notice.severity}: {notice.message}{tail}", file=sys.stderr)


def _hand_back_ctl_window(
    project: Path, run_dir: Path, state: RunState, predecessor: str | None, claimed: str | None
) -> None:
    """This window is about to exit without a usable session, so the window the
    record named before its claim is the run's again (#937)."""
    from .tui import launch  # import-safe: launch.py has no textual imports

    if claimed is not None and claimed != predecessor:
        with state_lock(run_dir):
            fault = launch.restore_ctl_window(project, run_dir.name, predecessor, claimed)
            if fault is not None:
                _report_ctl_window_fault(run_dir, fault, state)


def _bypass_permission_policy(pol):
    """``pol`` with every stage's ``adapter.permission_mode`` set back to bypass."""
    from dataclasses import replace

    adapter = pol.adapter
    return replace(
        pol,
        adapter=replace(
            adapter,
            permission_mode="bypass",
            **{
                stage: replace(getattr(adapter, stage), permission_mode=None)
                for stage in policy_mod.STAGES
            },
        ),
    )


def _resolve_config_refusal(
    project: Path, pol: policy_mod.Policy, state: RunState, paths: bmadconfig.ProjectPaths
) -> int | None:
    """The configuration refusals a resolve takes on ``paths`` before it arms
    anything: the isolation conflict, then the ticket-store topology. Returns the rc
    to abort with, or None to proceed. ``cmd_resolve`` takes it twice, before the
    interactive session and again after the confirm on the re-read config."""
    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    if (rc := _reject_parallel_source(pol, state)) is not None:
        return rc
    if (
        rc := _reject_store_topology(
            project,
            pol,
            runs.judged_store_source(state, _sweep_store_source(paths, pol)),
            recorded=runs.live_store_topology(state, project) or None,
            initiative=_store_initiative(state),
        )
    ) is not None:
        return rc
    return None


def _resolve_pre_session_gates(
    args: argparse.Namespace, project: Path, run_dir: Path, state: RunState
) -> int | None:
    """The entry refusals every resuming resolve takes before any side effect.
    Returns the rc ``cmd_resolve`` must return, or None to continue. Shared with
    the epic-close branch, so no session is spent on a resume that would refuse."""
    # DW-204/DW-229: the same probe `cmd_resume` takes, taken here at resolve's own
    # entry. `_resume_paused_run` cannot carry this gate for resolve — by the time
    # this flow reaches it the interactive session has run and `runs.rearm_escalation`
    # has spent the escalation, so a refusal there is a refusal after the side
    # effects. LAST in this gate block, not first: the refusals above answer "this
    # gesture does not apply to this run at all" (alias, live engine, not paused at an
    # escalation, no escalated story) and must not be displaced by a ledger-repair
    # steer that would not help. Mirrors `cmd_resume`, where the live-engine refusal
    # also wins outright and the ledger gate follows it.
    if (refusal := runs.unreadable_sweep_ledger(project, run_dir)) is not None:
        print(refusal, file=sys.stderr)
        return ExitCode.FAILURE

    # v7: a sweep resolves only on the initiative it started on — the resume's
    # refusal (`_prepare_resume_locked`), judged ahead of every dispatch below:
    # reverify, adopt and the re-arm each persist a transition before the resume
    # that would refuse it, and the interactive session would be spent first.
    # Re-judged after the confirm against the config the re-arm reads. An
    # unreadable config skips this early exit only, as the trust gate below
    # does; the resume's own config read refuses it.
    # Judged on the loaded paths, as the resume judges them, so a chained child's
    # sweep whose parent is no longer active is refused here too.
    if state.run_type == "sweep":
        try:
            pin_paths = bmadconfig.load_paths(project)
        except (bmadconfig.BmadConfigError, OSError):
            pin_paths = None
        if (
            pin_paths is not None
            and (conflict := runsetup.sweep_initiative_conflict(state, pin_paths)) is not None
        ):
            print(f"cannot resolve {run_dir.name}: {conflict}", file=sys.stderr)
            return 1

    # The resume's parallel fan-out refusal (`_reject_parallel_source`), judged
    # here for every path: `--reverify`, `--adopt-branch` and the re-arm each
    # persist a transition before the resume that would refuse it, and the
    # interactive session would be spent first. An abandon closes the run and
    # resumes nothing, so it is not judged. An unreadable policy skips this early
    # exit only; the resume's own policy read refuses it.
    if not getattr(args, "abandon", False):
        try:
            live_pol = policy_mod.load(_policy_path(project))
        except (policy_mod.PolicyError, OSError):
            live_pol = None
        if live_pol is not None and (rc := _reject_parallel_source(live_pol, state)) is not None:
            return rc

    # #496/#497: every resolve that resumes ends in the resume's plugin-trust refusal,
    # so judge it here — ahead of the reverify/adopt dispatches (each persists its
    # transition before resuming) and of the interactive session (a refusal after it
    # throws the conversation away). The post-confirm re-check below stays: a plugin
    # dir can change during the conversation. A re-arm-only resolve (`--no-resume`)
    # and an abandon (DW-535: it closes the run) launch nothing, so they are not
    # judged. An unreadable config skips this early exit only; the resume's own
    # config read refuses it, as before.
    if args.resume is not False and not getattr(args, "abandon", False):
        try:
            trust_paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
        except (bmadconfig.BmadConfigError, OSError):
            trust_paths = None
        if (
            trust_paths is not None
            and (
                rc := _reject_plugin_trust(
                    trust_paths,
                    policy_mod.load(_policy_path(project)),
                    _launch_plugin_grants(project),
                )
            )
            is not None
        ):
            return rc

    # The resume's ticket-store refusal, judged ahead of the reverify/adopt
    # dispatches for the same reason: each persists its transition before the
    # resume that would refuse a changed store. The re-arm path judges it below.
    early = getattr(args, "reverify", False) or getattr(args, "adopt_branch", False)
    if (
        early
        and state.source == worksource.SOURCE_TICKETS
        and (
            rc := _reject_store_topology(
                project,
                policy_mod.load(_policy_path(project)),
                state.source,
                recorded=runs.live_store_topology(state, project) or None,
                initiative=_store_initiative(state),
            )
        )
        is not None
    ):
        return rc
    return None


def cmd_resolve(args: argparse.Namespace) -> int:
    from .model import Phase

    # DW-535: `--abandon` closes the run, so "resume after this?" has no meaning —
    # pairing it with either answer is a usage error, refused before even the run lookup.
    if getattr(args, "abandon", False) and args.resume is not None:
        print(
            "error: --abandon closes the run, so there is nothing to resume — drop "
            "--resume/--no-resume (use --no-interactive to skip the confirm)",
            file=sys.stderr,
        )
        return ExitCode.USAGE
    # DW-591: `--at-reset` is `--no-interactive --resume` on a timer, so every flag
    # that answers otherwise is a usage error, refused before the run lookup too.
    if (usage := _at_reset_usage_error(args)) is not None:
        print(f"error: {usage}", file=sys.stderr)
        return ExitCode.USAGE
    if getattr(args, "at_reset", False):
        args.interactive = False
        args.resume = True
    project = _project(args)
    try:
        run_dir = runs.resolve_run_dir(project, args.run_id)
    except runs.RunRefError as e:
        print(str(e), file=sys.stderr)
        return 1
    if getattr(args, "_worker_drain_rearm", False) and run_dir.name != args.run_id:
        # `resolve <parent>` names a recorded worker run by its full id: a partial
        # match is some other run, never that worker.
        print(f"no such run: {args.run_id}", file=sys.stderr)
        return 1
    args.run_id = run_dir.name  # normalize so echoed hints show the full id
    # Ahead of EVERY side effect, not delegated to _resume_paused_run's gate:
    # this flow launches the interactive resolve session and re-arms the
    # escalation before it reaches that helper, and refusing after either
    # leaves the run re-armed-but-not-running (or a whole agent conversation
    # thrown away). Same rule, same message shape as the resume gate.
    if runs.run_id_aliases_control_session(run_dir.name):
        print(
            f"run {run_dir.name}: cannot resolve — its agent session name "
            f"({runs.session_name(run_dir.name)}) is the control session's own, so "
            "re-arming and resuming it would take over the live control session "
            "(ids of this shape are now refused at creation; this run predates "
            "that). The run directory and any worktree are intact: recover the "
            f"work by hand, then remove the run with `bmad-loop delete "
            f"{run_dir.name}` — stop and delete do not touch any session under "
            "this name",
            file=sys.stderr,
        )
        return 1
    state = load_state(run_dir)
    # Ahead of every side effect, for `_resume_paused_run`'s source gate: re-arming
    # (or even `--no-resume`) a run this version cannot drive mutates it, and the
    # resolve session would be spent before the resume refused.
    if (refusal := _unresumable_source(state)) is not None:
        print(f"cannot resolve {run_dir.name}: {refusal}", file=sys.stderr)
        return 1
    # DW-525: a FINISHED run has no resume to replay on, so `--reverify` there mints a
    # replay run for the named kept worktree unit instead. Routed ahead of the pause
    # gate (a finished run is not paused); every paused-run branch below is untouched.
    if getattr(args, "reverify", False) and state.finished:
        return _resolve_reverify_finished(args, project, run_dir, state)
    # Liveness comes ahead of the pause gate below: a resume clears the pause before
    # its engine starts (#958), so a resumed engine that is still running reads as
    # unpaused, and the true refusal is "still live", not "not paused".
    # Not a cleanup path, so the "unknown must not block" invariant does not apply:
    # an unverifiable-but-live pid must not be re-driven. A provably-live engine
    # always blocks (--force never bypasses it); unknown blocks unless the operator
    # vouches with --force — `stop` cannot verify or clear an unverifiable pid, so
    # without an escape hatch a squatted pid would lock resolve out forever.
    live = runs.engine_liveness(run_dir)
    if live == "alive":
        print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
        return 1
    if live == "unknown":
        if not args.force:
            print(
                f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                "refusing to re-arm. Confirm the engine process is gone, then re-run "
                "with --force (`stop` cannot verify or clear an unverifiable pid).",
                file=sys.stderr,
            )
            return 1
        print(
            f"run {args.run_id}: engine may still be live (unverifiable pid) — "
            "proceeding anyway (--force)",
            file=sys.stderr,
        )
    # A tickets run's epic-boundary pause, answered by closing the epic: routed ahead
    # of the escalation gate, which refuses it. Only a resolve with no mode flag takes
    # it (interactive or not); a mode flag on that pause keeps the refusal below.
    if (
        args.restore_patch is None
        and not getattr(args, "adopt_branch", False)
        and not getattr(args, "adopt_result", False)
        and not getattr(args, "reverify", False)
        and not getattr(args, "abandon", False)
        and not getattr(args, "at_reset", False)
    ):
        target = tickets_source.epic_close_target(state)
        if not (
            isinstance(target, tickets_source.EpicCloseRefusal)
            and target.code == tickets_source.EPIC_CLOSE_NOT_APPLICABLE
        ):
            return _resolve_epic_close(args, project, run_dir, state, target)
        # A coordinator paused at `worker-drain` by the run-wide usage-limit latch,
        # answered in one gesture: re-arm every usage-limited worker run, then resume
        # the parent. Routed ahead of the escalation gate, which refuses the stage;
        # `--story` (and every mode flag above) keeps that refusal, as does any other
        # drain cause.
        if not args.story and _usage_limit_worker_drain(state):
            return _resolve_worker_drain(args, project, run_dir, state)
    # DW-522: `--reverify --story <key>` may name a worktree unit under ANY pause
    # stage (an isolated defer never pauses the run); `reverify_refusal` decides
    # whether the named story qualifies. Everything else needs the escalation pause,
    # or no pause with the story still escalated (`runs.escalation_resolvable`, #958).
    reverify_named = bool(getattr(args, "reverify", False) and args.story)
    if not _resolve_pause_admits(state, reverify_named=reverify_named):
        print(
            runs.not_escalation_pause_message(args.run_id, state.paused_stage),
            file=sys.stderr,
        )
        return 1
    story_key = args.story or runs.default_escalation_key(state)
    task = state.tasks.get(story_key) if story_key else None
    reverify = getattr(args, "reverify", False)
    if story_key is not None and task is not None and task.phase == Phase.DEFERRED and not reverify:
        # DW-522: a deferred story has nothing to resolve, but its kept work may be
        # re-verifiable — point at the flag instead of a bare refusal.
        print(
            f"story {story_key} is deferred, not escalated — to re-verify its kept "
            f"work: bmad-loop resolve {args.run_id} --reverify",
            file=sys.stderr,
        )
        return 1
    # Unpaused (#958), only an unresolved escalation is resolvable: a named stories
    # attempt-0 wedge is lifted by fixing its disk state and resuming, never re-armed.
    if (
        story_key is None
        or task is None
        or task.phase not in ((Phase.ESCALATED, Phase.DEFERRED) if reverify else (Phase.ESCALATED,))
        or (not reverify_named and not runs.escalation_story_admitted(state, story_key))
    ):
        print(f"no escalated story to resolve in run {args.run_id}", file=sys.stderr)
        return 1

    if (rc := _resolve_pre_session_gates(args, project, run_dir, state)) is not None:
        return rc

    # DW-522: re-verify the kept attempt instead of re-arming. Behind the same gates
    # as --adopt-branch, and likewise ahead of the interactive session it never runs.
    if reverify:
        return _resolve_reverify(args, project, run_dir, state, task, story_key)

    # DW-386: adopt the kept branch instead of re-arming. Behind every gate above —
    # the same gates, in the same order, as the re-arm path — and ahead of the
    # interactive session, which adopting never runs.
    if getattr(args, "adopt_branch", False):
        return _resolve_adopt(args, project, run_dir, state, task, story_key)

    # DW-642: adopt a silent-channel triage attempt's surviving result.json. Behind
    # the same gates, and likewise ahead of the interactive session it never runs.
    if getattr(args, "adopt_result", False):
        return _resolve_adopt_result(args, project, run_dir, state, task, story_key)

    # DW-535: close an escalated replay run without merging its unit. Behind the same
    # gates, and likewise ahead of the interactive session it never runs.
    if getattr(args, "abandon", False):
        return _resolve_abandon(args, project, run_dir, state, task, story_key)

    # DW-591: wait out a usage-limit reset, then take this same path again. Behind
    # every entry refusal above, so an operator is refused now, not hours later.
    if getattr(args, "at_reset", False):
        return _resolve_at_reset(args, project, run_dir, state)

    pol = policy_mod.load(_policy_path(project))

    # intent-gap patch-restore latch (#2564), explicit-flag path: everything about
    # it (isolation mode, path containment) is knowable NOW — validate before the
    # interactive resolve session, not after a whole agent conversation the abort
    # would throw away. The resolution.json path can only be validated
    # post-session (below); build_context tells the agent up front when a restore
    # can't be honored so it never negotiates one.
    restore_patch: str | None = None
    if args.restore_patch is not None:
        restore_patch, err = _resolve_restore_patch(
            project, run_dir, story_key, args, pol, state, task
        )
        if err is not None:
            print(err, file=sys.stderr)
            return 1

    # DW-11: whether THIS gesture accepted a resolution, which is what gates the
    # `escalations_resolved_upto` watermark in `runs.rearm_escalation`. False here
    # covers `--no-interactive` deliberately: that path accepted nothing IN THIS
    # GESTURE (the human may have fixed the spec by hand, but nothing recorded which
    # escalations that answered), so the next cycle shows everything — today's
    # behavior, and the safe direction. Not derived from `resolution.json`: the marker
    # survives the re-arm that consumed it, so its presence says nothing about this
    # gesture.
    resolution_recorded = False
    if args.interactive:
        # The interactive session uses the CURRENT CLI project as cwd. Its code root
        # must come from the CURRENT config too: both can have moved since state.json
        # was written. This is best-effort observation only; the mandatory config
        # re-read after the human conversation remains the authority for re-arm.
        #
        # Read BEFORE `_make_adapters` so the refusal below can precede it. Ordering
        # only, no new failure mode: `load_paths` is a read, and the arm that cannot
        # read degrades exactly as it did when it sat lower.
        try:
            pre_session_paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
        except (bmadconfig.BmadConfigError, OSError):
            pre_session_code_root = state.code_root
        else:
            pre_session_code_root = pre_session_paths.repo_root
            # Refuse the unsupported config BEFORE the interactive session, not only
            # after it. Both inputs are already in hand here — `pol` was loaded at the
            # top of this function and is being read for `isolation` two calls below —
            # so the late refusal alone let an operator build adapters, converse with a
            # full agent session and answer the re-arm prompt, only to be handed rc 1
            # for a configuration knowable before any of it. `cmd_run` and `cmd_sweep`
            # refuse the same config before provisioning anything; this restores the
            # parity, and honours the rule the restore latch states one screen down
            # ("validate before the interactive resolve session, not after a whole
            # agent conversation the abort would throw away"). Ahead of the adapter
            # build for the same reason `cmd_run` puts it ahead of the queue and
            # worktree-clean gates: this one says the configuration cannot run at all,
            # so an adapter fault reported first would send the operator at the wrong
            # problem — and would be refused again anyway.
            #
            # It does NOT replace the refusal after the confirm: that one re-reads the
            # config, which is the authority for the re-arm and is the only check the
            # `--no-interactive` path reaches. This is a strictly earlier exit on the
            # same predicate, so an operator who declines still gets no config lecture.
            if (rc := _resolve_config_refusal(project, pol, state, pre_session_paths)) is not None:
                return rc
        # Past every entry refusal, this window now hosts the resolve session, so
        # it becomes the run's control window (#920). Under the lock a driving
        # resume publishes its pid in, and the liveness gate above is re-taken
        # there: a resume that accepted after it keeps the record. The other paths
        # claim when they resume (`_resume_paused_run`), or drive nothing.
        from .tui import launch  # import-safe: launch.py has no textual imports

        with state_lock(run_dir):
            live = runs.engine_liveness(run_dir)
            if live == "alive":
                print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if live == "unknown" and not args.force:
                print(
                    f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to re-arm; re-run with --force once it is gone",
                    file=sys.stderr,
                )
                return 1
            # Captured around the claim, so a session that cannot start can hand
            # the record back (#937).
            predecessor = launch.recorded_ctl_window(project, run_dir.name)
            _claim_ctl_window(project, run_dir, state)
            claimed = launch.recorded_ctl_window(project, run_dir.name)
        # From the claim on, any exit without a usable session hands the record
        # back: adapter and context setup can fail too, not just the session.
        try:
            # A human is present in a resolve session and its skill asks them
            # questions, so it keeps the profile's bypass args whatever the
            # run's `adapter.permission_mode`: a sandboxed mode that denies
            # AskUserQuestion would cripple it, and prompts here get answered.
            adapters = _make_adapters(project, run_dir, _bypass_permission_policy(pol))
            dev_cfg = pol.adapter.resolved("dev")
            model = dev_cfg.model
            effort = dev_cfg.effort
            _ctx_path, withheld, unreadable = resolve.build_context(
                state,
                run_dir,
                story_key,
                isolation=pol.unit_isolation,
                project_root=project,
                code_root=pre_session_code_root,
            )
            # The skill, the specs and the hooks are in the BMAD project, which in a
            # workspace is not the folder the command was pointed at.
            session_root = multirepo.documents_root(project)
            if pre_session_code_root != session_root:
                print(
                    f"warning: resolve session stays project-rooted at {session_root.as_posix()!r}; "
                    "code fixes and commits belong in the run's code root at "
                    f"{pre_session_code_root.as_posix()!r}",
                    file=sys.stderr,
                )
            print(f"launching resolve agent for {story_key} — converse, fix the spec, then exit…")
            # Only the session call answers "no interactive mode": a
            # NotImplementedError out of adapter or context setup is a setup
            # failure, and propagates through the hand-back below.
            try:
                produced = resolve.run_session(
                    adapters["dev"],
                    session_root,
                    run_dir,
                    story_key,
                    # This CALL precedes the re-arm below, so the generation it passes is
                    # the one still on disk — the pre-bump value. Not an ordering of the
                    # read: `rearm_escalation` reloads state and bumps its own copy, so
                    # this `task` object reads the same either way.
                    generation=task.generation,
                    model=model,
                    effort=effort,
                )
            except NotImplementedError:
                print(
                    "the dev adapter has no interactive session mode — fix the spec by hand, "
                    f"then: bmad-loop resolve {args.run_id} --no-interactive",
                    file=sys.stderr,
                )
                _hand_back_ctl_window(project, run_dir, state, predecessor, claimed)
                return 1
        except BaseException:
            # Setup failed, the dev CLI could not be spawned, or the session
            # died: the window exits all the same, so hand the record back first.
            _hand_back_ctl_window(project, run_dir, state, predecessor, claimed)
            raise
        # DW-11, second half. `produced` alone is not enough to record coverage,
        # because the watermark `rearm_escalation` stamps is `len(task.sessions)` — it
        # covers every recorded session, INCLUDING the ones whose artifacts this walk
        # could not read. `_gather_escalations` degrades on those by design (an
        # observation path must not raise out of an interactive command), but the
        # watermark turns that transient silence into a durable claim: the next cycle
        # reads the file fine and withholds it as already answered. So a skipped
        # artifact withholds COVERAGE instead. The cost is one repeated presentation;
        # the alternative cost is an escalation nobody ever sees.
        resolution_recorded = bool(produced) and not unreadable
        # DW-11. Reported to the operator, never into `context.json`: filtering the
        # agent's list silently would trade one misleading surface for another — the
        # human would have no way to tell "nothing else was ever raised" from "the rest
        # is hidden". Worded for what the code can prove: these entries were PRESENTED
        # to an earlier resolve cycle that recorded a resolution — not that any
        # particular one of them was individually answered.
        #
        # Printed here rather than beside the context build, because until
        # `run_session` returns without `NotImplementedError` this adapter is not known
        # to support an interactive session at all — and an operator whose command is
        # about to fail must not be told escalations were withheld from an agent that
        # never launched.
        if withheld:
            print(
                f"{withheld} earlier escalation(s) for {story_key} were not shown to the "
                "agent: they were presented to an earlier resolve cycle that recorded a "
                "resolution"
            )
        if produced and unreadable:
            # Only when a resolution WAS produced: with nothing recorded the watermark
            # would not have advanced anyway, and reporting a withheld coverage the
            # operator never had is noise. Counts, not paths — the operator's action is
            # the same for one unreadable artifact as for five, and the run-dir names
            # are not theirs to chase.
            print(
                f"{unreadable} session artifact(s) for {story_key} could not be read, so "
                "this resolution was NOT recorded as covering the escalations they hold "
                "— the next resolve will show every escalation for this story again",
                file=sys.stderr,
            )
        if not produced:
            print(
                f"no resolution recorded for {story_key} (agent did not write resolution.json)",
                file=sys.stderr,
            )
        # `pol` was read BEFORE a session that blocks on a human conversation of
        # arbitrary length, and everything below keys the re-arm on its isolation mode
        # while `_resume_paused_run` at the bottom of this function re-reads policy for
        # the engine. An edit made while the agent was open would therefore re-arm under
        # the old answer and re-drive under the new one — `none -> worktree` re-arms
        # treating the main-checkout edit as reachable, emits no hold, and then mounts a
        # fresh worktree cut from git that cannot see it: the escalation is spent and the
        # story re-wedges. Re-read so the re-arm and the engine agree, which is also what
        # lets the reachability gate below fire against the mode actually in force.
        # Unguarded, exactly like the first load above: nothing has been mutated yet, so
        # an unreadable policy aborts before the re-arm rather than guessing a mode — and
        # `resolution.json` is already on disk, so `--no-interactive` resumes the work.
        isolation_before_session = pol.unit_isolation
        pol = policy_mod.load(_policy_path(project))
        if pol.unit_isolation != isolation_before_session:
            print(
                f"warning: [scm] isolation changed "
                f"{isolation_before_session} -> {pol.unit_isolation} during the resolve "
                "session; re-arming against the new mode (the agent was told where the "
                "correction had to land under the old one)",
                file=sys.stderr,
            )

    # resolution.json restore latch: only exists after the session ran, so this
    # arm of the validation cannot be hoisted above it.
    if args.restore_patch is None:
        restore_patch, err = _resolve_restore_patch(
            project, run_dir, story_key, args, pol, state, task
        )
        if err is not None:
            print(err, file=sys.stderr)
            return 1

    # confirm-then-resume (args.resume: None = ask, True = auto, False = re-arm only)
    if args.resume is None and not _confirm(f"re-arm {story_key} and resume run {args.run_id}?"):
        print("cancelled — run is still paused at the escalation")
        return 0
    # The code root `runs.rearm_escalation` reads back OUT OF PROCESS
    # (`RunState.code_root`). `_resume_paused_run` re-stamps it because the engine it
    # arms works in `paths.repo_root` — but on THIS path the re-arm runs FIRST, so that
    # re-stamp lands too late to aim it: a `repo_root:` key added, changed or removed
    # while the run was paused split the two readers exactly the way the re-stamp exists
    # to prevent — the attempt baseline advanced (and `baseline_revision` re-stamped) in
    # the tree the run has LEFT, while the engine resumed at the bottom of this function
    # reset and measured in the new one, with no error anywhere.
    #
    # AFTER the confirm, deliberately: a cancelled resolve writes nothing, so the
    # divergence is still there for `resume` to report on its own terms.
    try:
        paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
    except (bmadconfig.BmadConfigError, OSError) as e:
        paths = None
        # An observation, so it degrades: without the config this process cannot NAME
        # the tree, and re-pointing the mirror at a guess is the one outcome worse than
        # leaving it alone. The re-arm then reads the root the run recorded — precisely
        # what it did before this seam existed — and the default flow's
        # `_resume_paused_run` raises on the same config moments later. Reported, never
        # silent: the write this could not aim is the whole subject of the block above.
        print(
            f"warning: run {args.run_id}: cannot read the project config to confirm the "
            f"code root ({e}) — re-arming against the root this run recorded",
            file=sys.stderr,
        )
    else:
        if args.interactive and paths.repo_root != pre_session_code_root:
            print(
                "error: the code root changed during the resolve session from "
                f"{pre_session_code_root.as_posix()!r} to {paths.repo_root.as_posix()!r}; "
                "the agent's guidance no longer names the tree the re-drive would use. "
                "No re-arm was performed; reconcile the code change, then run resolve again.",
                file=sys.stderr,
            )
            return 1
        # The SAME refusal `_resume_paused_run` makes, hoisted ahead of both writes
        # below — because aiming the mirror at the tree config.yaml names is only
        # correct for a configuration the orchestrator will actually run, and this is
        # not one. `worktree_isolation_conflict` fires exactly when `repo_root` does
        # not contain the project beside `isolation = "worktree"` (a disjoint layout;
        # DW-379 supports the nested one), so on that config the re-stamp
        # persisted the unsupported root and `rearm_escalation` then advanced the
        # attempt baseline (and re-stamped the spec's `baseline_revision`) against it
        # — all of it before `_resume_paused_run` at the bottom of this function
        # reached the refusal and returned 1.
        #
        # Everything about that was spent: the operator was told "re-armed <story>"
        # and then refused, and the story was no longer ESCALATED, so `resolve` — which
        # requires an escalation — could not re-run to correct it. The escalation was
        # burned on a gesture the orchestrator had already decided it would not honor.
        #
        # It also reached a configuration the baseline advance is not built for:
        # `runs` reads the code tree's HEAD, which is right in place and superseded
        # under isolation, but a disjoint isolated layout never runs at all — a path
        # that mutates first and refuses second made that configuration reachable, in
        # the one function that had ruled it out.
        #
        # Ordered after the confirm with the re-stamp, not before it: a cancelled
        # resolve still writes nothing, and an operator who declines is not owed a
        # config lecture about a gesture they did not make.
        if (rc := _resolve_config_refusal(project, pol, state, paths)) is not None:
            return rc
        # The sweep's initiative pin, re-judged: the active initiative can change
        # during the resolve session, and the re-arm below precedes the resume.
        # `paths` are re-rooted (`runs.paths_for_state`).
        if (
            conflict := runsetup.sweep_initiative_conflict(state, paths, rerooted=True)
        ) is not None:
            print(f"cannot resolve {args.run_id}: {conflict}", file=sys.stderr)
            return 1
        # #496/#497: the resume's plugin-trust refusal, hoisted ahead of the re-arm
        # for the same reason — a refusal after it has already spent the escalation.
        # A re-arm-only resolve (`--no-resume`) launches nothing, so it is not judged.
        if (
            args.resume is not False
            and (rc := _reject_plugin_trust(paths, pol, _launch_plugin_grants(project))) is not None
        ):
            return rc
    before_entries = runs.journal_entries_or_none(run_dir)
    outcome: runs.RearmOutcome | None = None
    try:
        with state_lock(run_dir):
            # The pre-session checks intentionally stay lock-free; this is the
            # mutation boundary, so repeat every state/liveness precondition from
            # the snapshot left by the preceding writer before restamping anything.
            fresh_state = load_state(run_dir, pin=state)
            if not runs.escalation_resolvable(fresh_state):
                print(
                    runs.not_escalation_pause_message(args.run_id, fresh_state.paused_stage),
                    file=sys.stderr,
                )
                return 1
            drain_of = getattr(args, "_worker_drain_of", None)
            if drain_of is not None and (fresh_state.worker_of, story_key) != drain_of:
                # Not the coordinator's worker for that ticket: the parent's record
                # names some other run or story than the one this resolve would re-arm.
                print(
                    f"run {args.run_id} is not run {drain_of[0]}'s worker for "
                    f"{drain_of[1]} (worker of: {fresh_state.worker_of or 'none'}, "
                    f"escalated story: {story_key}) — not re-arming",
                    file=sys.stderr,
                )
                return 1
            if getattr(args, "_worker_drain_rearm", False) and not _worker_usage_limit_pause(
                fresh_state, story_key
            ):
                # The parent's record of this worker named a usage limit; the worker's
                # own pause is the authority at the write. A worker resolved and resumed
                # on its own since may have escalated for another reason, which needs
                # its own resolve, never this unattended re-arm.
                print(
                    f"run {args.run_id} is no longer paused on a usage limit "
                    f"(now: {fresh_state.paused_reason or 'no pause reason'!r}) — not "
                    f"re-arming; resolve it alone: bmad-loop resolve {args.run_id}",
                    file=sys.stderr,
                )
                return 1
            waited_on = getattr(args, "at_reset_pause", None)
            if waited_on is not None and _at_reset_pause_identity(fresh_state) != waited_on:
                print(
                    f"the pause on run {args.run_id} changed while --at-reset was waiting "
                    f"(now: story {fresh_state.paused_story_key!r}, paused_limit_class "
                    f"{fresh_state.paused_limit_class!r}) — not re-arming",
                    file=sys.stderr,
                )
                return 1
            fresh_live = runs.engine_liveness(run_dir)
            if fresh_live == "alive":
                print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if fresh_live == "unknown" and not args.force:
                print(
                    f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to re-arm. Confirm the engine process is gone, then re-run "
                    "with --force (`stop` cannot verify or clear an unverifiable pid).",
                    file=sys.stderr,
                )
                return 1
            fresh_task = fresh_state.tasks.get(story_key)
            if fresh_task is None or fresh_task.phase != Phase.ESCALATED:
                print(f"no escalated story to resolve in run {args.run_id}", file=sys.stderr)
                return 1
            if fresh_task.generation != task.generation:
                print(
                    f"the escalation for {story_key} changed while resolve was in progress "
                    "— not re-arming",
                    file=sys.stderr,
                )
                return 1
            if paths is not None:
                if (moved := runs.restamp_code_root(run_dir, paths.repo_root)) is not None:
                    print(f"warning: {moved}", file=sys.stderr)
            outcome = runs.rearm_escalation(
                run_dir,
                story_key,
                restore_patch=restore_patch,
                isolated_redrive=pol.unit_isolation == "worktree",
                resolution_recorded=resolution_recorded,
                # The tree this invocation is acting in, which is also the tree
                # `build_context` published a `spec_file` from. `state.project` is where the
                # run was LAUNCHED and nothing re-stamps it, so a moved project would have
                # the agent edit one file and the re-arm flip another.
                project_root=project,
            )
    except runs.RearmError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        # In the `finally`, not after the `try`: `_stale_restore_residue` journals
        # BEFORE the re-stamp block that raises `RearmError`, so on that path the
        # records were already written and returning early threw them away — including
        # the commits PAIR (`stale-restore-commits` when the probe answered,
        # `rearm-commits-probe-failed` when it could not), whose whole point is that
        # nothing else will tell the human. An abort is when that residue matters most: the
        # re-arm half-ran and the operator has to decide what to do with the tree.
        if outcome is None:
            _echo_rearm_events(run_dir, before_entries)
    assert outcome is not None
    _echo_rearm_notices(outcome.notices)
    print(
        f"re-armed {story_key}"
        + (" (restoring the attempted change for review)" if restore_patch else "")
    )
    if args.resume is False:
        # A worker run re-armed by its coordinator's `resolve <parent>` is resumed by
        # that parent's resume (`_resolve_worker_drain`), so its own hint is not shown.
        if not getattr(args, "_worker_drain_rearm", False):
            print(f"resume when ready: bmad-loop resume {args.run_id}")
        else:
            # The parent's resume would resume this worker, so a hold stops it too.
            args.hold_resume = outcome.hold_resume
        return 0
    if outcome.hold_resume:
        # The re-arm SUCCEEDED — the task is armed and persisted — so this is a 0, and it
        # stops the GESTURE, not the run. `--resume` does not override it: that flag
        # skips the confirmation prompt, while the hold is not a question but a proof
        # that resuming now spends the escalation on a session that cannot route
        # (`runs.rearm_holds_the_resume`). The escape hatch is the command this prints,
        # which the operator reaches the moment their correction is committed.
        if state.worker_of and pol.unit_isolation == "worktree":
            # A parallel WORKER re-drives from the commit its coordinator pinned at
            # dispatch, which no correction reaches: name its two exits, not a commit.
            base = f" ({task.dispatch_base[:12]})" if task.dispatch_base else ""
            print(
                "NOT resuming in this gesture — this worker run re-drives from the "
                f"commit its coordinator pinned at dispatch{base}, which no correction "
                "can reach (see the warning above). Either `bmad-loop resume "
                f"{args.run_id}` re-drives {story_key} from that base as it stands, or "
                f"abandon the worker by leaving run {args.run_id} (and its coordinator "
                f"run {state.worker_of}) un-resumed."
            )
            return 0
        print(
            "NOT resuming in this gesture — the correction has to reach the re-drive "
            f"first (see the warning above). Then: bmad-loop resume {args.run_id}"
        )
        return 0
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        # We are inside the TUI's control-session window the user is attached to.
        # Tell them, hand the terminal back, and let the engine run on here — a
        # tmux pane keeps running after its client detaches.
        print(
            f"✓ resuming run {args.run_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {args.run_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, run_dir)


def _usage_limit_worker_drain(state: RunState) -> bool:
    """Whether ``state`` is a coordinator paused at ``worker-drain`` by the
    run-wide usage-limit latch with no lane pause
    (:func:`coordinator.usage_limit_drain`) and at least one usage-limited worker
    run to re-arm (:func:`coordinator.usage_limited_workers`): the pause
    :func:`_resolve_worker_drain` answers."""
    return (
        state.paused_stage == PAUSE_WORKER_DRAIN
        and usage_limit_drain(state.draining)
        and bool(
            usage_limited_workers(
                {k: WorkerRecord.from_dict(k, v) for k, v in state.workers.items()}
            )
        )
    )


def _worker_still_escalated(worker_state: RunState) -> bool:
    """Whether a worker run still owes the re-arm ``resolve <worker>`` makes: its
    pause admits a resolve (`runs.escalation_resolvable`) and the story that resolve
    would act on is still ESCALATED. A re-arm does not clear the worker's pause, so
    the escalated task is what tells a re-armed worker from one still waiting."""
    if not runs.escalation_resolvable(worker_state):
        return False
    key = runs.default_escalation_key(worker_state)
    task = worker_state.tasks.get(key) if key else None
    return task is not None and task.phase == Phase.ESCALATED


def _worker_usage_limit_pause(worker_state: RunState, story_key: str | None) -> bool:
    """Whether a worker run's OWN pause is still a usage-limit escalation of
    ``story_key``: paused at the escalation stage on that story, with a reason
    starting with :data:`~bmad_loop.escalation.USAGE_LIMIT_REASON_PREFIX` — the
    reason the coordinator copies into its worker record
    (:func:`coordinator.is_usage_limited`). The parent's record can be stale: a worker
    resolved and resumed on its own can escalate again for another reason. So
    ``resolve <parent>`` re-arms a worker only while this holds, read again under the
    worker's lock at the write. A cleared pause (#958) has no reason to read, so it is
    left to ``resolve <worker>``."""
    return (
        story_key is not None
        and worker_state.paused_stage == PAUSE_ESCALATION
        and worker_state.paused_story_key == story_key
        and (worker_state.paused_reason or "").startswith(USAGE_LIMIT_REASON_PREFIX)
    )


# The journal kinds that close a re-arm: the window of the latest re-arm's records
# opens after the previous one of these for the same story.
_REARM_CLOSES = frozenset({"story-escalation-resolved", "rearm-aborted"})


def _worker_rearm_held(worker_dir: Path, story_key: str) -> bool | None:
    """Whether the latest re-arm of ``story_key`` in a worker run journaled a record
    that holds the resume (`runs.rearm_holds_the_resume`), or None when the worker's
    journal cannot be read.

    A re-arm journals its holding records before its closing
    ``story-escalation-resolved``, so the window runs from just after the previous
    re-arm's close (resolved or aborted) for that story to the latest
    ``story-escalation-resolved``. A re-run of ``resolve <parent>`` reads it for a
    worker an interrupted earlier run already re-armed, whose hold otherwise lived
    only in that earlier invocation.

    A holding record after the last close is a torn re-arm: `runs.rearm_escalation`
    saves the task PENDING before it appends the closing record, so a failed append
    leaves the worker re-armed with its hold unclosed. That holds too — a missing close
    is no proof the hold was settled."""
    entries = runs.journal_entries_or_none(worker_dir)
    if entries is None:
        return None
    mine = [e for e in entries if e.get("story_key") == story_key]
    last_close = max((i for i, e in enumerate(mine) if e.get("kind") in _REARM_CLOSES), default=-1)
    if any(runs.rearm_holds_the_resume(e) for e in mine[last_close + 1 :]):
        return True
    closes = [i for i, e in enumerate(mine) if e.get("kind") == "story-escalation-resolved"]
    if not closes:
        return False
    for entry in reversed(mine[: closes[-1]]):
        if entry.get("kind") in _REARM_CLOSES:
            break
        if runs.rearm_holds_the_resume(entry):
            return True
    return False


def _rearmed_worker_holds(record: WorkerRecord, worker_dir: Path, worker_state: RunState) -> bool:
    """Whether a worker that ``resolve <parent>`` skips as no longer escalated was
    re-armed by an earlier, interrupted ``resolve <parent>`` whose re-arm held the
    resume: still paused on its usage limit (a re-arm does not clear the pause; a
    resume does) and the latest re-arm journaled a holding record
    (:func:`_worker_rearm_held`). An unreadable worker journal holds too, with a
    warning: resuming would re-drive a worker whose hold nothing could rule out."""
    if not _worker_usage_limit_pause(worker_state, record.story_key):
        return False
    held = _worker_rearm_held(worker_dir, record.story_key)
    if held is None:
        print(
            f"warning: worker run {record.run_id}: cannot read its journal to tell whether "
            "its re-arm held the resume — treating it as held",
            file=sys.stderr,
        )
        return True
    if held:
        print(f"worker run {record.run_id} for {record.story_key}: its re-arm held the resume")
    return held


def _worker_drain_identity(state: RunState) -> tuple[Any, ...]:
    """The usage-limit drain episode a ``resolve <parent>`` confirm names: the
    parent's pause facts, its drain record and its usage-limited worker records,
    each in full. Only the parent's engine writes these, so while it is not live they
    hold still. A drain that ended and began again for the same worker run does not
    keep them: the re-adopted worker has a new pid (and its new limit a new reset
    time), so a resume between this invocation's confirm and its resume reads as a
    changed drain rather than as the one the operator agreed to."""
    workers = usage_limited_workers(
        {k: WorkerRecord.from_dict(k, v) for k, v in state.workers.items()}
    )
    return (
        state.paused_stage,
        state.paused_reason,
        state.paused_story_key,
        state.paused_reset_at,
        state.paused_limit_class,
        json.dumps(state.draining, sort_keys=True, default=str),
        tuple(json.dumps(r.to_dict(), sort_keys=True, default=str) for r in workers),
    )


def _resolve_worker_drain(
    args: argparse.Namespace, project: Path, run_dir: Path, state: RunState
) -> int:
    """``resolve`` on a coordinator's usage-limit ``worker-drain`` pause
    (:func:`_usage_limit_worker_drain`): re-arm every usage-limited worker run in
    dispatch order, then resume the parent, whose re-adoption resumes each re-armed
    worker run itself.

    ``cmd_resolve`` has run the parent's alias, source and liveness gates; this takes
    the shared pre-session gates, the confirm (``args.resume is None``; declining
    writes nothing), the configuration refusals on the live config
    (:func:`_resolve_config_refusal`), then re-checks the parent under its lock — still this pause,
    engine not live — before the first worker is touched. The parent lock is never
    held across a worker's resolve. Each worker is re-armed by ``cmd_resolve`` itself
    (``--no-interactive --no-resume``, never ``--force``), so it keeps every refusal
    ``resolve <worker>`` makes and re-arms through ``runs.rearm_escalation``.

    The locked re-check also refuses when the drain differs from the one listed before
    the confirm (:func:`_worker_drain_identity`): the operator agreed to re-arm those
    workers on that drain, and the final resume is bound to the same identity. A
    project config that cannot be read refuses before any worker write when a resume
    follows, since that resume would refuse it after the workers were re-armed. A
    recorded worker with no run directory stops the gesture rather than reaching a
    nested resolve by a partial run ref. A worker
    no longer escalated (:func:`_worker_still_escalated`) is skipped, so the gesture is
    re-runnable; one escalated for a reason other than its usage limit
    (:func:`_worker_usage_limit_pause`, re-checked by the nested resolve under the
    worker's lock) is skipped and left to ``resolve <worker>``. The first worker that
    fails stops the gesture with that worker's rc and the parent stays paused. A worker
    re-arm that holds the resume (`runs.rearm_holds_the_resume`) lets the remaining
    workers re-arm, then leaves the parent paused, since its resume would resume that
    worker; a re-run keeps the hold of a worker an earlier run re-armed
    (:func:`_rearmed_worker_holds`). No resolve agent runs: a usage limit has no spec
    to fix.
    """
    run_id = run_dir.name
    if (rc := _resolve_pre_session_gates(args, project, run_dir, state)) is not None:
        return rc
    confirmed_drain = _worker_drain_identity(state)
    workers = usage_limited_workers(
        {k: WorkerRecord.from_dict(k, v) for k, v in state.workers.items()}
    )
    names = ", ".join(f"{r.run_id} ({r.story_key})" for r in workers)
    print(
        f"run {run_id} is draining on a usage limit — no resolve agent runs; "
        f"usage-limited worker run(s): {names}"
    )
    if args.resume is None and not _confirm(
        f"re-arm each usage-limited worker run still escalated and resume run {run_id}?"
    ):
        print("cancelled — run is still paused at the worker drain")
        return 0
    # The parent's configuration refusals on the live config, as the escalation path
    # takes them after its confirm: ahead of the first worker write.
    pol = policy_mod.load(_policy_path(project))
    try:
        paths = runs.paths_for_state(
            bmadconfig.load_paths(project, want_tickets=runs.resolves_as_tickets(state)), state
        )
    except (bmadconfig.BmadConfigError, OSError) as e:
        if args.resume is not False:
            # The resume reads this config with the same lookup and would refuse it
            # after every worker was re-armed: refuse before the first worker write.
            print(
                f"cannot resolve {run_id}: cannot read the project config ({e}) — the "
                "resume would refuse it after the workers were re-armed; nothing was "
                f"re-armed. Fix the config, then re-run `bmad-loop resolve {run_id}`",
                file=sys.stderr,
            )
            return 1
        print(
            f"warning: run {run_id}: cannot read the project config to check it ({e}) — "
            "the resume's own config read refuses an unreadable one",
            file=sys.stderr,
        )
    else:
        if (rc := _resolve_config_refusal(project, pol, state, paths)) is not None:
            return rc
    with state_lock(run_dir):
        if not runs.is_run(run_dir):
            print(f"no such run: {run_id}", file=sys.stderr)
            return 1
        fresh = load_state(run_dir, pin=state)
        if fresh.paused_stage != PAUSE_WORKER_DRAIN or not usage_limit_drain(fresh.draining):
            print(
                f"the pause on run {run_id} changed while resolve was in progress "
                f"(stage: {fresh.paused_stage or 'none'}) — not re-arming",
                file=sys.stderr,
            )
            return 1
        live = runs.engine_liveness(run_dir)
        if live == "alive":
            print(f"run {run_id} is still live — stop it first", file=sys.stderr)
            return 1
        if live == "unknown" and not args.force:
            print(
                f"run {run_id}: engine may still be live (unverifiable pid) — "
                "refusing to re-arm. Confirm the engine process is gone, then re-run "
                "with --force (`stop` cannot verify or clear an unverifiable pid).",
                file=sys.stderr,
            )
            return 1
        workers = usage_limited_workers(
            {k: WorkerRecord.from_dict(k, v) for k, v in fresh.workers.items()}
        )
        if _worker_drain_identity(fresh) != confirmed_drain:
            print(
                f"the usage-limit drain of run {run_id} changed while resolve was in "
                f"progress (usage-limited worker runs now: "
                f"{', '.join(r.run_id for r in workers) or 'none'}) — not re-arming; "
                f"re-run `bmad-loop resolve {run_id}` to review them",
                file=sys.stderr,
            )
            return 1
    held: WorkerRecord | None = None
    for record in workers:
        worker_dir = runs.run_dir_for(project, record.run_id)
        if not runs.is_run(worker_dir):
            # Never handed to the nested resolve: its run ref lookup would fall back to
            # a partial match and could name an unrelated run.
            print(
                f"worker run {record.run_id} for {record.story_key} has no run directory "
                f"— not re-arming; run {run_id} stays paused. Inspect the worker, then "
                f"resume the parent: bmad-loop resume {run_id}",
                file=sys.stderr,
            )
            return 1
        worker_state = load_state(worker_dir)
        if not _worker_still_escalated(worker_state):
            print(
                f"worker run {record.run_id} for {record.story_key} is no longer "
                "escalated — skipped"
            )
            if held is None and _rearmed_worker_holds(record, worker_dir, worker_state):
                held = record
            continue
        if not _worker_usage_limit_pause(worker_state, runs.default_escalation_key(worker_state)):
            print(
                f"worker run {record.run_id} for {record.story_key} is escalated for "
                f"another reason ({worker_state.paused_reason or 'no pause reason'!r}) "
                f"— skipped; resolve it alone: bmad-loop resolve {record.run_id}"
            )
            continue
        print(f"re-arming worker run {record.run_id} for {record.story_key}")
        worker_args = argparse.Namespace(**vars(args))
        worker_args.run_id = record.run_id
        worker_args.interactive = False
        worker_args.resume = False
        worker_args.force = False
        worker_args.story = None
        worker_args.restore_patch = None
        worker_args.adopt_branch = False
        worker_args.adopt_result = False
        worker_args.reverify = False
        worker_args.abandon = False
        worker_args.at_reset = False
        worker_args._worker_drain_rearm = True
        # The coordinator and ticket this re-arm is for, re-checked under the worker's
        # lock by the nested resolve.
        worker_args._worker_drain_of = (run_id, record.story_key)
        worker_args.hold_resume = False
        rc = cmd_resolve(worker_args)
        if rc != 0:
            print(
                f"worker run {record.run_id} for {record.story_key} was not re-armed — "
                f"run {run_id} stays paused. Clear the refusal above, then re-run "
                f"`bmad-loop resolve {run_id}` (worker runs already re-armed are "
                f"skipped), or re-arm it alone with `bmad-loop resolve {record.run_id}`",
                file=sys.stderr,
            )
            return rc
        if worker_args.hold_resume and held is None:
            held = record
    if held is not None:
        # The worker's own warning names the target branch, but a worker re-drives
        # from the commit its coordinator pinned at dispatch (`dispatch_base`), so a
        # correction committed on the target never reaches it: say what resume does.
        # Shown with `--no-resume` too, in place of the bare resume hint.
        base = f" {held.dispatch_base[:12]}" if held.dispatch_base else ""
        lead = (
            f"run {run_id} left paused (--no-resume)"
            if args.resume is False
            else f"NOT resuming run {run_id}"
        )
        print(
            f"{lead} — worker {held.run_id}'s re-arm held the resume (see above). "
            "A worker re-drives "
            f"from its pinned dispatch base{base}, not from the target branch, so a "
            "correction committed on the target does not reach it. Either `bmad-loop "
            f"resume {run_id}` re-drives {held.story_key} from that base as it stands, "
            f"or abandon worker {held.run_id} by leaving run {run_id} paused."
        )
        return 0
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {run_id}")
        return 0

    # Bound to the drain the operator confirmed, by the resume under the lock that
    # clears the pause. The parent's lock was released for the worker re-arms, so
    # another resume could have settled the parent on a new pause in between. The
    # terminal is handed back only once the resume has accepted the run, so that
    # refusal reaches the operator who asked.
    def same_drain(fresh: RunState) -> str | None:
        if _worker_drain_identity(fresh) == confirmed_drain:
            return None
        return (
            f"the usage-limit drain of run {run_id} changed while resolve was in progress "
            f"(stage: {fresh.paused_stage or 'none'}) — not resuming; re-run "
            f"`bmad-loop resolve {run_id}` to review it"
        )

    from .tui import launch  # import-safe: launch.py has no textual imports

    def hand_back() -> None:
        if launch.in_ctl_session():
            print(
                f"✓ resuming run {run_id} in the background — "
                f"watch it in the TUI, or: bmad-loop attach {run_id}"
            )
            launch.detach_client()

    return _resume_paused_run(project, run_dir, expect=same_drain, on_accepted=hand_back)


class _EpicCloseUnverifiable(Exception):
    """The epic-close verify cannot run at all: the run recorded no store to read
    dirt from, the epic folder cannot be located in that store's repo, or the tree
    cannot be read. ``resolve`` exits 1 and the run stays paused."""


@dataclass(frozen=True)
class _EpicCloseLocation:
    """Where the epic-close of a paused tickets run works, located once before the
    session so the session's prompt and the verify read the same folders: the
    run's tree pin (``pin``, ``folder``), its rebased ``initiative`` folder, the
    epic's folder, the recorded store ``versioning`` and the ``repo`` it commits in
    (None for ``none``), and ``prefix``, the epic folder relative to that repo."""

    pin: str | None
    folder: Path | None
    initiative: Path
    epic_folder: Path
    versioning: str
    repo: Path | None
    prefix: str


def _locate_epic_close(
    project: Path, state: RunState, paths: bmadconfig.ProjectPaths, slug: str
) -> _EpicCloseLocation:
    """Locate epic ``slug`` of the paused tickets run ``state`` for its close.
    Raises :class:`_EpicCloseUnverifiable` for what no closure answers: a chained
    run whose config no longer names its parent, an unrecorded or unknown
    versioning (a tickets run with no initiative folder at its start records
    none), no recorded initiative folder, or an epic folder that cannot be located
    or sits outside the repo whose dirt is read."""
    try:
        pin, folder = runs.recorded_tree_pin(state, project, project)
    except bmadconfig.BmadConfigError as e:
        raise _EpicCloseUnverifiable(str(e)) from e
    topology = runs.live_store_topology(state, project)
    versioning = topology.get("versioning")
    repo: Path | None
    if versioning == "code-repo":
        repo = paths.repo_root
    elif versioning == "store-repo":
        store_repo = topology.get("store_repo")
        if not store_repo:
            raise _EpicCloseUnverifiable(
                f"run {state.run_id} recorded a store-repo ticket store with no repository"
            )
        repo = Path(store_repo)
    elif versioning == "none":
        repo = None
    else:
        raise _EpicCloseUnverifiable(
            f"run {state.run_id} recorded no ticket-store versioning ({versioning!r}), so "
            "there is no repo to check the epic folder in"
        )
    if not state.initiative_folder:
        raise _EpicCloseUnverifiable(f"run {state.run_id} recorded no initiative folder")
    initiative = runs.rebase_recorded_project_path(Path(state.initiative_folder), state, project)
    try:
        epic_folder = ticketlayout.epic_folder(initiative, slug)
    except OSError as e:
        raise _EpicCloseUnverifiable(f"cannot locate epic {slug} in {initiative}: {e}") from e
    prefix = ""
    if repo is not None:
        # `dirty_paths` keys are relative to the repo it reads, as the tickets
        # engine's dirty-initiative gate reads them: a folder outside that repo has
        # no prefix there, and comparing anyway would read unrelated paths as clean.
        try:
            prefix = epic_folder.resolve().relative_to(repo.resolve()).as_posix()
        except (OSError, RuntimeError, ValueError) as e:
            raise _EpicCloseUnverifiable(
                f"epic folder {epic_folder.as_posix()} is not inside the repo at "
                f"{repo.as_posix()} whose changes it is checked against ({e})"
            ) from e
    return _EpicCloseLocation(pin, folder, initiative, epic_folder, versioning, repo, prefix)


def _epic_close_check(
    project: Path, located: _EpicCloseLocation, slug: str
) -> tuple[str, list[str]]:
    """``(status, missing)`` for epic ``slug`` at ``located``: the epic file's
    status from the run's pinned tree (``"absent"`` when the tree lists no such
    epic) and :func:`resolve.epic_close_missing` over the dirt of the repo the
    run's recorded store topology versions — the epic folder only, never the rest
    of that repo. Each missing line names the epic; empty means verified.

    A git status that cannot be read is one missing line, not clean. A tree read
    fault raises :class:`_EpicCloseUnverifiable`."""
    try:
        view = _status_ticket_tree(project, located.pin, folder=located.folder).status()
    except tickettree.TicketsError as e:
        raise _EpicCloseUnverifiable(
            f"cannot read the ticket tree: tickets.py {e.kind}: {e}"
        ) from e
    row = next((epic for epic in view.epics if epic.slug == slug), None)
    status = row.status if row is not None else "absent"
    dirty: list[str] = []
    git_fault: str | None = None
    if located.repo is not None:
        try:
            dirty = list(verify.dirty_paths(located.repo))
        except verify.GitError as e:
            git_fault = f"cannot read the git status of {located.repo.as_posix()}: {e}"
    missing = resolve.epic_close_missing(status, dirty, located.prefix, located.versioning)
    if git_fault is not None:
        missing.append(git_fault)
    return status, [f"epic {slug}: {line}" for line in missing]


def _epic_pause_moved(state: RunState, slug: str) -> bool:
    """Whether ``state`` (re-read under the run lock) is no longer paused at epic
    ``slug``'s closure: a rival resume took the run, or it paused elsewhere."""
    return state.paused_stage != PAUSE_EPIC_BOUNDARY or state.paused_story_key != slug


def _resolve_epic_close(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
    target: tickets_source.EpicCloseTarget | tickets_source.EpicCloseRefusal,
) -> int:
    """``resolve`` on a tickets run's ``epic-boundary`` pause: an interactive
    resolve first opens bmad-agent-po for the person to close and commit the epic
    (:func:`resolve.run_epic_close_session`); either gesture then verifies that the
    epic is closed (:func:`_epic_close_check`), journals the outcome and resumes the
    run. ``cmd_resolve`` has run the alias, source and liveness gates; this takes
    the classification's refusal causes, the shared pre-session and configuration
    gates, then the skill probe, the locate and the session (interactive only, the
    configuration gates again after it), the verify, the confirm, a locked re-check
    of the pause and the post-confirm plugin-trust refusal. The session's exit code
    is journaled, never trusted. An unverified epic stays paused with only its
    journal rows written."""
    run_id = args.run_id
    if isinstance(target, tickets_source.EpicCloseRefusal):
        print(f"cannot resolve {run_id}: {target.step}", file=sys.stderr)
        if target.paused_reason:
            print(f"  paused: {target.paused_reason}", file=sys.stderr)
        return 1
    slug = target.slug
    if args.story and args.story != slug:
        print(f"run {run_id} is paused at epic {slug}'s closure, not {args.story}", file=sys.stderr)
        return 1
    if (rc := _resolve_pre_session_gates(args, project, run_dir, state)) is not None:
        return rc
    pol = policy_mod.load(_policy_path(project))
    # Read as tickets, as the resume reads it (`_prepare_resume_locked`): a mixed
    # install's leftover v6 keys must not resolve this run's config as v6.
    want_tickets = runs.resolves_as_tickets(state)
    try:
        paths = runs.paths_for_state(
            bmadconfig.load_paths(project, want_tickets=want_tickets), state
        )
    except (bmadconfig.BmadConfigError, OSError) as e:
        print(f"cannot resolve {run_id}: cannot read the BMAD config: {e}", file=sys.stderr)
        return 1
    if (rc := _resolve_config_refusal(project, pol, state, paths)) is not None:
        return rc
    if args.interactive:
        # The skill probe the tickets engine takes before its retrospective session,
        # taken before anything is claimed: a session with no bmad-agent-po skill
        # is a conversation that cannot close the epic.
        from .adapters.profile import ProfileError, get_profile

        try:
            # located as the session will load it: a user-root copy counts under
            # `[skills] user_roots`, exactly as the run's own sessions resolve one
            epic_scope = skill_locate.scope_for(
                get_profile(pol.adapter.resolved("dev").name, project),
                resolve_user=pol.skills.user_roots,
            )
        except ProfileError as e:
            print(
                f"cannot resolve {run_id}: cannot load the dev adapter profile: {e}",
                file=sys.stderr,
            )
            return 1
        # The skill, the ticket tree and the hooks are in the BMAD project, which in a
        # workspace is not the folder the command was pointed at.
        skill = paths.project / epic_scope.tree / resolve.EPIC_CLOSE_SKILL / "SKILL.md"
        if epic_scope.tree and (
            skill_locate.locate(paths.project, epic_scope, resolve.EPIC_CLOSE_SKILL) is None
        ):
            print(
                f"cannot resolve {run_id}: the dev adapter's skill tree has no "
                f"{skill.as_posix()} — close epic {slug} by hand and commit it, then: "
                f"bmad-loop resolve {run_id} --no-interactive",
                file=sys.stderr,
            )
            return 1
    # Located before the session, so no conversation is spent on a run the verify
    # cannot judge, and the session's prompt names the folders the verify reads.
    try:
        located = _locate_epic_close(project, state, paths, slug)
    except _EpicCloseUnverifiable as e:
        print(f"cannot resolve {run_id}: {e} — run is still paused at epic {slug}", file=sys.stderr)
        return 1
    if args.interactive:
        try:
            prompt = resolve.epic_close_prompt(
                slug=slug,
                initiative=state.initiative,
                initiative_folder=located.initiative,
                epic_file=ticketlayout.epic_file(located.initiative, slug),
                retrospective=ticketlayout.retrospective_doc(located.initiative, slug),
                verdict=target.verdict,
                parent=state.parent_initiative,
                rejected=target.rejected,
                versioning=located.versioning,
                repo=located.repo,
            )
        except (OSError, ValueError) as e:
            print(
                f"cannot resolve {run_id}: cannot build the epic-close prompt for {slug}: {e}",
                file=sys.stderr,
            )
            return 1
        # This window now hosts the epic-close session, so it becomes the run's
        # control window (#920), claimed as `cmd_resolve`'s escalation arm claims it.
        from .tui import launch  # import-safe: launch.py has no textual imports

        with state_lock(run_dir):
            live = runs.engine_liveness(run_dir)
            if live == "alive":
                print(f"run {run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if live == "unknown" and not args.force:
                print(
                    f"run {run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to resolve; re-run with --force once it is gone",
                    file=sys.stderr,
                )
                return 1
            predecessor = launch.recorded_ctl_window(project, run_dir.name)
            _claim_ctl_window(project, run_dir, state)
            claimed = launch.recorded_ctl_window(project, run_dir.name)
        try:
            # A human is present and the skill asks them questions, so the session
            # keeps the profile's bypass args, as the resolve session does.
            adapter = _make_adapters(project, run_dir, _bypass_permission_policy(pol))["dev"]
            dev_cfg = pol.adapter.resolved("dev")
            cli_name = getattr(getattr(adapter, "profile", None), "name", None) or getattr(
                adapter, "name", ""
            )
            with state_lock(run_dir):
                Journal(run_dir, pin=state).append(
                    "epic-close-session-start", epic_ref=slug, verdict=target.verdict, cli=cli_name
                )
            print(f"launching bmad-agent-po for epic {slug} — close and commit it, then exit…")
            # Only the session call answers "no interactive mode", as in the
            # escalation arm.
            try:
                session_rc = resolve.run_epic_close_session(
                    adapter,
                    paths.project,
                    run_dir,
                    slug,
                    prompt,
                    model=dev_cfg.model,
                    effort=dev_cfg.effort,
                    skill_dir=skill_locate.prompt_skill_dir(paths.project, epic_scope, prompt),
                )
            except NotImplementedError:
                print(
                    f"the dev adapter has no interactive session mode — close {slug} with "
                    f"bmad-agent-po and commit it, then: bmad-loop resolve {run_id} "
                    "--no-interactive",
                    file=sys.stderr,
                )
                _hand_back_ctl_window(project, run_dir, state, predecessor, claimed)
                return 1
        except BaseException:
            _hand_back_ctl_window(project, run_dir, state, predecessor, claimed)
            raise
        with state_lock(run_dir):
            # `delete --force` can remove the run during the conversation: said,
            # never recreated by the journal write.
            if not runs.is_run(run_dir):
                print(f"no such run: {run_dir.name}", file=sys.stderr)
                return 1
            Journal(run_dir, pin=state).append(
                "epic-close-session-end", epic_ref=slug, rc=session_rc
            )
        # The conversation may have edited the config: judge it again, as
        # `cmd_resolve` does after its session.
        pre_session_root = paths.repo_root
        pol = policy_mod.load(_policy_path(project))
        try:
            paths = runs.paths_for_state(
                bmadconfig.load_paths(project, want_tickets=want_tickets), state
            )
        except (bmadconfig.BmadConfigError, OSError) as e:
            print(f"cannot resolve {run_id}: cannot read the BMAD config: {e}", file=sys.stderr)
            return 1
        # The epic folder was located in the pre-session tree, so a moved code root
        # would verify one tree and resume in another (the escalation arm's refusal).
        if paths.repo_root != pre_session_root:
            print(
                f"cannot resolve {run_id}: the code root changed during the epic-close "
                f"session from {pre_session_root.as_posix()!r} to "
                f"{paths.repo_root.as_posix()!r} — run is still paused at epic {slug}",
                file=sys.stderr,
            )
            return 1
        if (rc := _resolve_config_refusal(project, pol, state, paths)) is not None:
            return rc
    try:
        status, missing = _epic_close_check(project, located, slug)
    except _EpicCloseUnverifiable as e:
        print(f"cannot resolve {run_id}: {e} — run is still paused at epic {slug}", file=sys.stderr)
        return 1
    with state_lock(run_dir):
        if not runs.is_run(run_dir):
            print(f"no such run: {run_dir.name}", file=sys.stderr)
            return 1
        # The verify ran lock-free (it spawns tickets.py and git), so a rival resume
        # may have taken the run meanwhile: a verdict on a pause that is gone is not
        # this run's record. The resume below re-checks again after the confirm.
        if _epic_pause_moved(load_state(run_dir, pin=state), slug):
            print(
                f"the pause for {slug} changed while resolve was in progress — not resuming",
                file=sys.stderr,
            )
            return 1
        if missing:
            Journal(run_dir, pin=state).append(
                "epic-close-unverified", epic_ref=slug, missing=missing
            )
        else:
            Journal(run_dir, pin=state).append("epic-close-verified", epic_ref=slug, status=status)
    if missing:
        for line in missing:
            print(line, file=sys.stderr)
        print(f"close it and commit, then: bmad-loop resolve {run_id} --no-interactive")
        return 1
    print(f"epic {slug} reads {status} with a clean epic folder")
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {run_id}")
        return 0
    if args.resume is None and not _confirm(f"resume run {run_id}?"):
        print(f"cancelled — run is still paused at epic {slug}")
        return 0
    with state_lock(run_dir):
        # The checks above ran lock-free: repeat them against the last writer's state.
        if _epic_pause_moved(load_state(run_dir, pin=state), slug):
            print(
                f"the pause for {slug} changed while resolve was in progress — not resuming",
                file=sys.stderr,
            )
            return 1
        fresh_live = runs.engine_liveness(run_dir)
        if fresh_live == "alive":
            print(f"run {run_id} is still live — stop it first", file=sys.stderr)
            return 1
        if fresh_live == "unknown" and not args.force:
            print(
                f"run {run_id}: engine may still be live (unverifiable pid) — "
                "refusing to resume. Confirm the engine process is gone, then re-run "
                "with --force (`stop` cannot verify or clear an unverifiable pid).",
                file=sys.stderr,
            )
            return 1
    # #496/#497: the plugin dir can change while the confirm waits, so judge the
    # resume's plugin-trust refusal again on the re-read policy.
    pol = policy_mod.load(_policy_path(project))
    if (rc := _reject_plugin_trust(paths, pol, _launch_plugin_grants(project))) is not None:
        return rc
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        print(
            f"✓ resuming run {run_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {run_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, run_dir)


# `resolve --at-reset`'s default margin past the reset (DW-591): long enough for the
# provider's usage window to have rolled over when the resume's first session starts.
AT_RESET_DEFAULT_MARGIN_MIN = 2
# The longest one sleep of the wait runs, so Ctrl-C ends it promptly.
_AT_RESET_SLICE_S = 1.0


def _at_reset_now() -> datetime:
    """The wall clock `resolve --at-reset` waits against (a test seam)."""
    return datetime.now(timezone.utc)


_at_reset_sleep = time.sleep  # a test seam, beside `_at_reset_now`


def _at_reset_usage_error(args: argparse.Namespace) -> str | None:
    """Why ``resolve``'s ``--at-reset``/``--margin-min`` flags cannot go together
    with the rest of the command line, or None (DW-591)."""
    margin = getattr(args, "margin_min", None)
    if not getattr(args, "at_reset", False):
        return "--margin-min applies only with --at-reset" if margin is not None else None
    if margin is not None and margin < 0:
        return f"--margin-min must be >= 0: got {margin}"
    for flag, given in (
        ("--no-resume", args.resume is False),
        ("--abandon", getattr(args, "abandon", False)),
        ("--restore-patch", args.restore_patch is not None),
        ("--adopt-branch", getattr(args, "adopt_branch", False)),
        ("--adopt-result", getattr(args, "adopt_result", False)),
        ("--reverify", getattr(args, "reverify", False)),
    ):
        if given:
            return (
                f"--at-reset re-arms and resumes with no resolve agent once the reset "
                f"passes, so it cannot be combined with {flag}"
            )
    return None


def _at_reset_refusal(state: RunState, pol: policy_mod.Policy, now: datetime) -> str | None:
    """Why ``resolve --at-reset`` cannot wait on this run's pause, or None. Read from
    the facts the pause recorded (``paused_limit_class``, ``paused_reset_at``),
    never from the pause reason's prose."""
    run_id = state.run_id
    limit_class = state.paused_limit_class
    if limit_class is None:
        return f"run {run_id} is not paused on a usage limit (no paused_limit_class recorded)"
    if limit_class == USAGE_LIMIT_BLOCKED:
        return (
            f"run {run_id} is paused on a blocking usage limit (paused_limit_class: "
            f"{USAGE_LIMIT_BLOCKED}) — credit exhaustion never auto-resumes; add credits "
            f"or switch model, then: bmad-loop resolve {run_id} --no-interactive"
        )
    if limit_class != USAGE_LIMIT_WAIT:
        return f"run {run_id} has an unrecognized paused_limit_class {limit_class!r}"
    reset = usagereset.resolved_reset(state.paused_reset_at)
    if reset is None:
        return (
            f"run {run_id}'s usage-limit reset did not resolve to a time (no "
            "paused_reset_at recorded; the pause reason carries the raw text) — wait it "
            f"out, then: bmad-loop resolve {run_id} --no-interactive"
        )
    cap = pol.limits.quota_wait_max_min
    ahead = datetime.fromisoformat(reset) - now
    if cap and ahead > timedelta(minutes=cap):
        return (
            f"run {run_id}'s usage-limit reset {reset} is {ahead.total_seconds() / 60:.0f} "
            f"min away, past the {cap}-min cap ([limits] quota_wait_max_min)"
        )
    return None


def _resolve_at_reset(
    args: argparse.Namespace, project: Path, run_dir: Path, state: RunState
) -> int:
    """``resolve --at-reset`` (DW-591), past every entry refusal ``cmd_resolve``
    makes: refuse a pause it cannot time, wait in this foreground process until
    the recorded reset plus ``--margin-min`` (no wait once that has passed), then
    run ``cmd_resolve`` again as ``--no-interactive --resume`` so every check is
    re-taken on the state after the wait. The wait writes nothing but its two
    journal rows; Ctrl-C leaves the run paused and exits ``INTERRUPTED``."""
    now = _at_reset_now()
    if (
        refusal := _at_reset_refusal(state, policy_mod.load(_policy_path(project)), now)
    ) is not None:
        print(f"cannot resolve {args.run_id} --at-reset: {refusal}", file=sys.stderr)
        return 1
    margin_min = AT_RESET_DEFAULT_MARGIN_MIN if args.margin_min is None else args.margin_min
    reset_at = state.paused_reset_at
    assert reset_at is not None  # `_at_reset_refusal` refused an unresolved reset
    wake = datetime.fromisoformat(reset_at) + timedelta(minutes=margin_min)
    if wake > now:
        print(
            f"waiting for the usage-limit reset: resolving run {args.run_id} at "
            f"{wake.astimezone():%Y-%m-%d %H:%M:%S %Z} ({wake.isoformat()}); "
            "Ctrl-C leaves it paused",
            file=sys.stderr,
        )
        # Under the hold cleanup removes a run in, so a removed run is not recreated.
        with state_lock(run_dir):
            if not runs.is_run(run_dir):
                print(f"no such run: {run_dir.name}", file=sys.stderr)
                return 1
            Journal(run_dir, pin=state).append(
                "at-reset-wait-start",
                reset_at=reset_at,
                margin_min=margin_min,
                wake_at=wake.isoformat(),
            )
        interrupted = False
        try:
            while (left := (wake - _at_reset_now()).total_seconds()) > 0:
                _at_reset_sleep(min(left, _AT_RESET_SLICE_S))
        except KeyboardInterrupt:
            interrupted = True
        with state_lock(run_dir):
            if runs.is_run(run_dir):
                Journal(run_dir, pin=state).append(
                    "at-reset-wait-end",
                    wake_at=wake.isoformat(),
                    interrupted=interrupted,
                    waited_s=round((_at_reset_now() - now).total_seconds(), 3),
                )
        if interrupted:
            print(
                f"interrupted — run {args.run_id} is still paused; nothing was re-armed",
                file=sys.stderr,
            )
            return ExitCode.INTERRUPTED
    else:
        print(
            f"the usage-limit reset {reset_at} (+{margin_min} min margin) has passed — "
            f"resolving run {args.run_id} now",
            file=sys.stderr,
        )
    args.at_reset = False
    args.margin_min = None
    # The pause this process waited on. Another resolve or resume during the wait can
    # leave a different pause in its place (another story, a later reset, a blocking
    # limit), so the post-wait pass re-arms only when the pause is still this one.
    args.at_reset_pause = _at_reset_pause_identity(state)
    return cmd_resolve(args)


def _at_reset_pause_identity(state: RunState) -> tuple[str | None, str | None, str | None]:
    """The facts that name the usage-limit pause ``resolve --at-reset`` waits on."""
    return (state.paused_story_key, state.paused_limit_class, state.paused_reset_at)


def _resolve_adopt(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
    task: StoryTask,
    story_key: str,
) -> int:
    """`resolve --adopt-branch` (DW-386): finish an escalated story from its kept
    worktree branch instead of re-driving it from scratch.

    `cmd_resolve` has already run the shared gates (alias, paused-at-escalation,
    liveness, ESCALATED story, sweep ledger). This adds the kept-work preconditions,
    confirms, re-checks everything under the run lock and hands the state
    transaction to `runs.adopt_escalated_branch`; the resumed engine then commits
    and merges the branch through its COMMITTING recovery arm. No interactive
    session runs, and review, `pre_commit_gate` workflows and the story's own
    `[verify]` pass are NOT re-run; `[verify]` still runs on the integration
    candidate per `[scm] verify_candidate`."""
    from .model import Phase

    if (refusal := runs.adopt_refusal(state, task, story_key)) is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    print(
        f"warning: adopting {task.branch} bypasses automated checks for {story_key} — "
        "review, pre_commit_gate workflows and the story's own [verify] pass are not "
        "re-run ([verify] still runs on the integration candidate per [scm] "
        "verify_candidate); the kept branch is committed and merged as-is on your word "
        "that it is finished",
        file=sys.stderr,
    )
    if args.resume is None and not _confirm(
        f"adopt kept branch {task.branch} of {story_key} and resume run {args.run_id}?"
    ):
        print("cancelled — run is still paused at the escalation")
        return 0
    try:
        with state_lock(run_dir):
            # Same mutation-boundary re-check as the re-arm path: the checks above
            # ran lock-free, so repeat them against the state left by the last writer.
            fresh_state = load_state(run_dir, pin=state)
            if not runs.escalation_resolvable(fresh_state):
                print(
                    runs.not_escalation_pause_message(args.run_id, fresh_state.paused_stage),
                    file=sys.stderr,
                )
                return 1
            fresh_live = runs.engine_liveness(run_dir)
            if fresh_live == "alive":
                print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if fresh_live == "unknown" and not args.force:
                print(
                    f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to adopt. Confirm the engine process is gone, then re-run "
                    "with --force (`stop` cannot verify or clear an unverifiable pid).",
                    file=sys.stderr,
                )
                return 1
            fresh_task = fresh_state.tasks.get(story_key)
            if fresh_task is None or fresh_task.phase != Phase.ESCALATED:
                print(f"no escalated story to resolve in run {args.run_id}", file=sys.stderr)
                return 1
            if fresh_task.generation != task.generation:
                print(
                    f"the escalation for {story_key} changed while resolve was in progress "
                    "— not adopting",
                    file=sys.stderr,
                )
                return 1
            branch = runs.adopt_escalated_branch(run_dir, story_key)
    except runs.RearmError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"adopted {branch} for {story_key} — it commits and merges on resume")
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {args.run_id}")
        return 0
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        print(
            f"✓ resuming run {args.run_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {args.run_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, run_dir)


def _adopt_result_refusal(state: RunState, task: StoryTask, story_key: str) -> str | None:
    """Why ``resolve --adopt-result`` (DW-642) cannot apply to this run, or None:
    a sweep paused at the escalation on a triage task whose pause reason is a
    silent hook channel. Read from the pause fields, which the engine wrote."""
    if state.run_type != "sweep":
        return f"--adopt-result applies only to sweep runs (run {state.run_id} is a {state.run_type} run)"
    if not TRIAGE_KEY_RE.match(story_key):
        return (
            f"--adopt-result adopts a triage attempt's result.json; {story_key} is not a "
            "triage task (migration and bundle tasks are not adoptable)"
        )
    if state.paused_stage != PAUSE_ESCALATION or state.paused_story_key != story_key:
        return (
            f"run {state.run_id} is not paused at the escalation of {story_key} "
            f"(stage: {state.paused_stage or 'none'}, story: {state.paused_story_key or 'none'})"
        )
    if not (state.paused_reason or "").startswith(HOOK_CHANNEL_SILENT_PREFIX):
        return (
            f"run {state.run_id} is not paused on a silent hook channel — --adopt-result "
            "applies only to a `hook channel silent:` pause"
        )
    if task.phase != Phase.ESCALATED:
        return f"{story_key} is not escalated (phase: {task.phase})"
    return None


def _adopt_marker_document(
    story_key: str, task: StoryTask, task_id: str, artifact: TriageArtifact
) -> str:
    """The ``adopt-<key>.json`` marker `SweepEngine._consume_triage_adoption` reads."""
    return json.dumps(
        {
            "story_key": story_key,
            "task_id": task_id,
            "attempt": task.attempt,
            "generation": task.generation,
            "sha256": artifact.sha256,
            "mtime_ns": artifact.mtime_ns,
            "size": artifact.size,
            "adopted_at": datetime.now(timezone.utc).isoformat(),
        },
        indent=2,
    )


def _resolve_adopt_result(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
    task: StoryTask,
    story_key: str,
) -> int:
    """``resolve --adopt-result`` (DW-642): use the result.json a silent-channel
    triage attempt left behind as the sweep's triage plan, on the operator's word.

    `cmd_resolve` has already run the shared gates. This refuses anything but a
    sweep paused ``hook channel silent:`` on a triage task, reads the attempt's
    artifact once (hashing and parsing the same bytes), refuses one that carries a
    CRITICAL escalation, validates it structurally on a copy, and shows it in full. Only an explicit ``y`` continues: no flag
    skips the confirm, and EOF declines. Under the run lock it re-checks the
    pause, the engine's liveness, the task's phase/attempt/generation and the
    artifact's sha256, then writes ``adopt-<key>.json`` and journals
    ``sweep-triage-adopt-confirmed``. The resumed engine re-validates the artifact
    against the live ledger before using it. Nothing here completes the session or
    touches the ledger."""
    if (refusal := _adopt_result_refusal(state, task, story_key)) is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    task_id = triage_attempt_id(task)
    relaunch = f"`bmad-loop resume {args.run_id}` relaunches triage instead"
    try:
        artifact = read_triage_artifact(run_dir, task_id)
    except (OSError, ValueError, RecursionError) as e:
        print(
            f"error: cannot adopt the result.json of {task_id}: {type(e).__name__}: {e} "
            f"— {relaunch}",
            file=sys.stderr,
        )
        return 1
    if artifact is None:
        print(
            f"error: triage attempt {task_id} left no result.json "
            f"({triage_artifact_path(run_dir, task_id)}) — {relaunch}",
            file=sys.stderr,
        )
        return 1
    # The session path escalates on a CRITICAL before it validates a plan; a
    # session that asked for a human is not overruled by adopting its document.
    if (critical := critical_session_reason("triage", artifact.doc)) is not None:
        print(
            f"error: the result.json of {task_id} carries a {display_critical_reason(critical)}"
            f" — adopting it would bypass that escalation; {relaunch}",
            file=sys.stderr,
        )
        return 1
    # `validate_triage` normalizes its argument in place; the operator is shown
    # the document as written.
    plan, errors = validate_triage(json.loads(json.dumps(artifact.doc)), None)
    if plan is None:
        print(
            f"error: the result.json of {task_id} is not a valid triage plan: "
            + "; ".join(errors)
            + f" — {relaunch}",
            file=sys.stderr,
        )
        return 1
    mtime = datetime.fromtimestamp(artifact.mtime_ns / 1e9, tz=timezone.utc).astimezone()
    print(f"triage attempt {task_id} of {story_key} left this result.json before its pause:")
    print(f"  path:   {artifact.path}")
    print(f"  mtime:  {mtime.isoformat()}")
    print(f"  size:   {artifact.size} bytes")
    print(f"  sha256: {artifact.sha256}")
    print(
        f"  plan:   {len(plan.bundles)} bundle(s), {len(plan.decisions)} decision(s), "
        f"{len(plan.already_resolved)} already resolved, {len(plan.blocked)} blocked, "
        f"{len(plan.skip)} skipped, over {len(plan.open_ids)} open entr(ies)"
    )
    # ASCII-escaped: the document is session-written, and every control or
    # non-ASCII character reaches the terminal as a \u escape, never raw.
    print("----- result.json -----")
    print(json.dumps(artifact.doc, indent=2, ensure_ascii=True))
    print("----- end result.json -----")
    print(
        f"warning: the triage session of {story_key} never completed (its hook channel "
        "was silent), so nothing vouches for this document but you; adopting it uses it "
        "as the sweep's triage plan without a new session. The resumed sweep re-checks "
        "it against the live ledger and pauses if it no longer fits",
        file=sys.stderr,
    )
    marker = adopt_marker_path(run_dir, story_key)
    recorded = os.path.lexists(marker)
    if recorded:
        print(
            f"an adoption is already recorded ({marker}): declining below withdraws it, "
            "so a plain resume relaunches triage"
        )
    # Never skipped: not by --resume, --no-interactive or --force. The confirm is
    # the human gesture that stands in for the session completion.
    if not _confirm(f"adopt this result.json as the triage plan of run {args.run_id}?"):
        # A marker an earlier confirm left would otherwise still be adopted by the
        # next plain resume: the decline is the operator's latest word.
        if recorded:
            with state_lock(run_dir):
                # Cleanup removes the run under this same hold: a run removed while
                # the operator read the document has nothing left to withdraw, and
                # the Journal below must not recreate its directory.
                if not runs.is_run(run_dir):
                    print(f"no such run: {run_dir.name}", file=sys.stderr)
                    return 1
                try:
                    marker.unlink(missing_ok=True)
                except OSError as e:
                    print(
                        f"error: cannot withdraw the recorded adoption {marker}: {e} — "
                        "delete it before resuming",
                        file=sys.stderr,
                    )
                    return 1
                Journal(run_dir, pin=state).append(
                    "sweep-triage-adopt-withdrawn", story_key=story_key, task_id=task_id
                )
            print(f"the earlier adoption of {task_id}'s result.json was withdrawn")
        print("cancelled — run is still paused at the escalation")
        return 0
    with state_lock(run_dir):
        # The checks above ran lock-free: repeat them against the last writer's
        # state — first that cleanup has not removed the run during the confirm.
        if not runs.is_run(run_dir):
            print(f"no such run: {run_dir.name}", file=sys.stderr)
            return 1
        fresh_state = load_state(run_dir, pin=state)
        if (
            fresh_state.paused_stage,
            fresh_state.paused_story_key,
            fresh_state.paused_reason,
        ) != (state.paused_stage, state.paused_story_key, state.paused_reason):
            print(
                f"the pause of run {args.run_id} changed while resolve was in progress "
                "— not adopting",
                file=sys.stderr,
            )
            return 1
        fresh_live = runs.engine_liveness(run_dir)
        if fresh_live == "alive":
            print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
            return 1
        if fresh_live == "unknown" and not args.force:
            print(
                f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                "refusing to adopt. Confirm the engine process is gone, then re-run "
                "with --force (`stop` cannot verify or clear an unverifiable pid).",
                file=sys.stderr,
            )
            return 1
        fresh_task = fresh_state.tasks.get(story_key)
        if fresh_task is None or fresh_task.phase != Phase.ESCALATED:
            print(f"no escalated story to resolve in run {args.run_id}", file=sys.stderr)
            return 1
        if (fresh_task.generation, fresh_task.attempt) != (task.generation, task.attempt):
            print(
                f"the escalation for {story_key} changed while resolve was in progress "
                "— not adopting",
                file=sys.stderr,
            )
            return 1
        try:
            current = read_triage_artifact(run_dir, task_id)
        except (OSError, ValueError, RecursionError) as e:
            current = None
            changed = f"it can no longer be read ({type(e).__name__}: {e})"
        else:
            changed = "it is gone" if current is None else "its bytes changed"
        if current is None or current.sha256 != artifact.sha256:
            print(
                f"error: the result.json of {task_id} changed after it was shown — "
                f"{changed}; not adopting (re-run resolve to see it again)",
                file=sys.stderr,
            )
            return 1
        try:
            atomic_write_text_confined(
                marker,
                _adopt_marker_document(story_key, fresh_task, task_id, current),
                confine_root=runs._project_of_run_dir(run_dir),
            )
        except OSError as e:
            print(f"error: cannot write the adoption marker {marker}: {e}", file=sys.stderr)
            return 1
        Journal(run_dir, pin=fresh_state).append(
            "sweep-triage-adopt-confirmed",
            story_key=story_key,
            task_id=task_id,
            sha256=current.sha256,
        )
    print(
        f"adoption of {task_id}'s result.json recorded ({marker}) — the resumed sweep "
        "re-validates it against the live ledger and uses it instead of launching triage"
    )
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {args.run_id}")
        return 0
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        print(
            f"✓ resuming run {args.run_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {args.run_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, run_dir)


def _resolve_abandon(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
    task: StoryTask,
    story_key: str,
) -> int:
    """`resolve <replay-run> --abandon` (DW-535): close an escalated replay run whose
    unit is superseded, keeping its branch and removing its worktree.

    `cmd_resolve` has already run the shared gates (alias, paused-at-escalation,
    liveness, ESCALATED story, sweep ledger). This adds `unitreplay.abandon_refusal`,
    confirms (skipped by `--no-interactive`; `--resume`/`--no-resume` were refused as
    a usage error), re-checks pause, liveness, phase and generation under the run lock
    and hands the transaction to `unitreplay.abandon_replay_run`. No session and no
    engine run; the board, the ledger and the origin run are never written."""
    from .model import Phase
    from .unitreplay import AbandonError, abandon_refusal, abandon_replay_run

    if (refusal := abandon_refusal(state, task, story_key)) is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    try:
        paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
    except (bmadconfig.BmadConfigError, OSError) as e:
        print(
            f"error: cannot read the BMAD config to abandon run {args.run_id}: {e}", file=sys.stderr
        )
        return 1
    print(
        f"warning: abandoning replay run {args.run_id} removes the kept worktree of "
        f"{story_key} ({task.worktree_path}) and closes the run unmerged; branch "
        f"{task.branch} is kept. Uncommitted tracked and untracked changes (plus the "
        "run's own spec/board/ledger copies), or commits on a detached HEAD the branch "
        "lacks, are parked on a refs/attempt-preserve-dirty/*-abandon ref first; other "
        "git-ignored files are removed with the worktree, and an integration candidate "
        "kept from a failed compose is discarded",
        file=sys.stderr,
    )
    if args.interactive and not _confirm(
        f"abandon replay run {args.run_id} ({story_key}, branch {task.branch})?"
    ):
        print("cancelled — run is still paused at the escalation")
        return 0
    try:
        with state_lock(run_dir):
            # The checks above ran lock-free: repeat them against the last writer's state.
            fresh_state = load_state(run_dir, pin=state)
            if not runs.escalation_resolvable(fresh_state):
                print(
                    runs.not_escalation_pause_message(args.run_id, fresh_state.paused_stage),
                    file=sys.stderr,
                )
                return 1
            fresh_live = runs.engine_liveness(run_dir)
            if fresh_live == "alive":
                print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if fresh_live == "unknown" and not args.force:
                print(
                    f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to abandon. Confirm the engine process is gone, then re-run "
                    "with --force (`stop` cannot verify or clear an unverifiable pid).",
                    file=sys.stderr,
                )
                return 1
            fresh_task = fresh_state.tasks.get(story_key)
            if fresh_task is None or fresh_task.phase != Phase.ESCALATED:
                print(f"no escalated story to resolve in run {args.run_id}", file=sys.stderr)
                return 1
            if fresh_task.generation != task.generation:
                print(
                    f"the escalation for {story_key} changed while resolve was in progress "
                    "— not abandoning",
                    file=sys.stderr,
                )
                return 1
            outcome = abandon_replay_run(run_dir, story_key, paths=paths)
    except AbandonError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if outcome.branch_kept:
        print(f"abandoned replay run {args.run_id}: {story_key} kept on branch {outcome.branch}")
    else:
        print(
            f"abandoned replay run {args.run_id}: branch {outcome.branch} of {story_key} "
            "no longer exists"
        )
    if outcome.ref is not None and outcome.ref_pruned:
        print(
            f"warning: an earlier abandon attempt parked the worktree's unmerged work on "
            f"{outcome.ref}, but that ref has since been pruned (scm.preserve_keep); the "
            "work is no longer recoverable from it",
            file=sys.stderr,
        )
    elif outcome.ref is not None:
        print(
            f"unmerged work from its worktree is parked on {outcome.ref} (kept within "
            "scm.preserve_keep; copy it to a branch to keep it longer)"
        )
    return 0


def _resolve_pause_admits(state: RunState, *, reverify_named: bool) -> bool:
    """Whether `resolve` may act on ``state``'s pause: `runs.escalation_resolvable`
    (the escalation pause, or no pause with a story still escalated, #958); any
    pause for `--reverify --story <key>` (DW-522), whose `runs.reverify_refusal`
    then admits only a worktree unit off the escalation pause. One rule for
    `cmd_resolve`'s entry gate and `_resolve_reverify`'s locked re-check."""
    if reverify_named:
        return state.paused_stage is not None
    return runs.escalation_resolvable(state)


def _resolve_reverify(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
    task: StoryTask,
    story_key: str,
) -> int:
    """`resolve --reverify` (DW-522): re-verify a DEFERRED or environment-fault
    ESCALATED story's kept attempt instead of re-driving it.

    `cmd_resolve` has already run the shared gates (alias, paused-at-escalation — or
    paused at all for a named `--story`, `_resolve_pause_admits` — liveness,
    deferred-or-escalated story, sweep ledger). This adds the kept-work
    preconditions (`runs.reverify_refusal`), states what the replay will claim,
    confirms, re-checks everything under the run lock and hands the state
    transaction to `runs.rearm_for_reverify`; the resumed engine's reverify arm then
    replays verify on the tree and reviews and commits it on a pass. No dev session
    and no resolve agent run. The code root is deliberately NOT re-stamped: a moved
    root means the kept attempt lives in the other tree, which the refusal names."""
    from .model import Phase

    explicit_story = bool(args.story)
    refusal = runs.reverify_refusal(
        state,
        task,
        story_key,
        run_dir=run_dir,
        project_root=project,
        explicit_story=explicit_story,
    )
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    mounted = bool(task.worktree_path)
    root = Path(task.worktree_path) if mounted else Path(state.code_root)
    try:
        head = verify.rev_parse_head(root)
    except verify.GitError as e:
        print(f"error: cannot read HEAD of {root} ({e})", file=sys.stderr)
        return 1
    where = (
        f"in its kept worktree: the attempt is branch {task.branch} at {root}"
        if mounted
        else f"in place: the attempt is the tree at {root}"
    )
    lands = (
        "the unit merges into the target branch on a pass"
        if mounted
        else "the story commits on a pass"
    )
    print(
        f"re-verifying {story_key} {where} — HEAD "
        f"{head[:12]} above baseline {(task.baseline_commit or '')[:12]}, plus any "
        "uncommitted changes. Commits/changes made since the pause are included in the "
        "story's squashed commit. No dev session and no resolve agent run: the [verify] "
        f"commands are replayed, then review follows policy and {lands}",
        file=sys.stderr,
    )
    if args.resume is None and not _confirm(
        f"re-verify the kept work of {story_key} and resume run {args.run_id}?"
    ):
        print("cancelled — run is still paused")
        return 0
    before_entries = runs.journal_entries_or_none(run_dir)
    outcome: runs.RearmOutcome | None = None
    try:
        with state_lock(run_dir):
            # Same mutation-boundary re-check as the re-arm path: the checks above
            # ran lock-free, so repeat them against the state left by the last writer.
            fresh_state = load_state(run_dir, pin=state)
            if not _resolve_pause_admits(fresh_state, reverify_named=explicit_story):
                print(
                    runs.not_escalation_pause_message(args.run_id, fresh_state.paused_stage),
                    file=sys.stderr,
                )
                return 1
            fresh_live = runs.engine_liveness(run_dir)
            if fresh_live == "alive":
                print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
                return 1
            if fresh_live == "unknown" and not args.force:
                print(
                    f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                    "refusing to re-verify. Confirm the engine process is gone, then re-run "
                    "with --force (`stop` cannot verify or clear an unverifiable pid).",
                    file=sys.stderr,
                )
                return 1
            fresh_task = fresh_state.tasks.get(story_key)
            if (
                fresh_task is None
                or fresh_task.phase != task.phase
                or fresh_task.phase not in (Phase.DEFERRED, Phase.ESCALATED)
            ):
                print(
                    f"no deferred or escalated story to re-verify in run {args.run_id}",
                    file=sys.stderr,
                )
                return 1
            if fresh_task.generation != task.generation:
                print(
                    f"story {story_key} changed while resolve was in progress — not re-arming",
                    file=sys.stderr,
                )
                return 1
            outcome = runs.rearm_for_reverify(
                run_dir, story_key, project_root=project, explicit_story=explicit_story
            )
    except runs.RearmError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        # as the re-arm path: a re-arm that aborted after journaling still owes its
        # records to the operator
        if outcome is None:
            _echo_rearm_events(run_dir, before_entries)
    assert outcome is not None
    _echo_rearm_notices(outcome.notices)
    print(f"re-armed {story_key} for re-verification — verify replays on resume")
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {args.run_id}")
        return 0
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        print(
            f"✓ resuming run {args.run_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {args.run_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, run_dir)


def _resolve_reverify_finished(
    args: argparse.Namespace,
    project: Path,
    run_dir: Path,
    state: RunState,
) -> int:
    """`resolve <finished-run> --reverify --story <key>` (DW-525): replay a finished
    run's kept DEFERRED worktree unit in a NEW replay run (`unitreplay`).

    `_resolve_reverify`'s shape: liveness gate → `runs.standalone_replay_refusal` →
    the resume preflights the replay run will face (git floor, isolation conflict,
    parallel fan-out source, store topology, base skills, plugin trust) plus a
    clean main checkout on the run's target branch, which the unit merges into →
    HEAD read → printed claim → `_confirm` (skipped when
    `--resume`/`--no-resume` is given) → `unitreplay.mint_replay_run`, whose locked
    re-check repeats the refusal → `--no-resume` hint or `_resume_paused_run` on the
    replay run. The finished run stays finished; its state.json is never written."""
    from .unitreplay import ReplayError, mint_replay_run

    story_key = args.story
    if not story_key:
        print(
            f"error: run {args.run_id} is finished — name the deferred worktree unit to "
            f"replay with `bmad-loop resolve {args.run_id} --reverify --story <key>`",
            file=sys.stderr,
        )
        return 1
    live = runs.engine_liveness(run_dir)
    if live == "alive":
        print(f"run {args.run_id} is still live — stop it first", file=sys.stderr)
        return 1
    if live == "unknown":
        if not args.force:
            print(
                f"run {args.run_id}: engine may still be live (unverifiable pid) — "
                "refusing to replay. Confirm the engine process is gone, then re-run "
                "with --force (`stop` cannot verify or clear an unverifiable pid).",
                file=sys.stderr,
            )
            return 1
        print(
            f"run {args.run_id}: engine may still be live (unverifiable pid) — "
            "proceeding anyway (--force)",
            file=sys.stderr,
        )
    task = state.tasks.get(story_key)
    if task is None:
        print(f"error: run {args.run_id} has no task for story {story_key}", file=sys.stderr)
        return 1
    refusal = runs.standalone_replay_refusal(
        state, task, story_key, run_dir=run_dir, project_root=project
    )
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    try:
        paths = runs.paths_for_state(bmadconfig.load_paths(project), state)
    except bmadconfig.BmadConfigError as e:
        print(f"error: cannot read the BMAD config ({e})", file=sys.stderr)
        return 1
    pol = policy_mod.load(_policy_path(project))
    # The resume preflights the replay run will face, taken BEFORE anything is minted
    # so a refusal there cannot strand a replay run that holds a lease on the kept
    # worktree.
    if (rc := _reject_under_floor_git(paths.project)) is not None:
        return rc
    if (rc := _reject_isolation_conflict(paths, pol)) is not None:
        return rc
    # The replay run is a sprint-status story run (`unitreplay._replay_state`), as
    # the finished run is (`runs.standalone_replay_refusal` admits no other source),
    # so the resume's parallel fan-out refusal judges the same on either state.
    if (rc := _reject_parallel_source(pol, state)) is not None:
        return rc
    if (
        rc := _reject_store_topology(
            project,
            pol,
            state.source,
            recorded=runs.live_store_topology(state, project) or None,
            initiative=_store_initiative(state),
        )
    ) is not None:
        return rc
    plugin_grants = _launch_plugin_grants(project)  # read ONCE, for both preflights
    if not _require_base_skills(
        paths.project,
        pol,
        paths.repo_root,
        plugin_grants,
        workspace_root=paths.workspace_root,
        review_owed=task.salvage_refile_pending,
    ):
        return 1
    # #496/#497: the resume's plugin-trust preflight, mirrored ahead of the mint.
    if (rc := _reject_plugin_trust(paths, pol, plugin_grants)) is not None:
        return rc
    target = state.target_branch
    try:
        clean = verify.worktree_clean(paths.repo_root, project=paths.project)
        on = verify.current_branch(paths.repo_root)
    except verify.GitError as e:
        print(f"error: cannot inspect the main checkout ({e})", file=sys.stderr)
        return 1
    if on != target:
        print(
            f"error: the main checkout is on {on!r}, not run {args.run_id}'s target "
            f"branch {target!r}, which the unit merges into — `git checkout {target}` "
            "first",
            file=sys.stderr,
        )
        return 1
    if not clean:
        print(
            "error: the main checkout is not clean — commit or stash first (the unit "
            "merges into it)",
            file=sys.stderr,
        )
        return 1
    # Located on the live project, as `standalone_replay_refusal` checked it.
    wt = runs.rebase_recorded_project_path(Path(task.worktree_path), state, project)
    try:
        head = verify.rev_parse_head(wt)
    except verify.GitError as e:
        print(f"error: cannot read HEAD of {wt} ({e})", file=sys.stderr)
        return 1
    # The hold lands on the run that physically holds the tree (the lender), which for
    # a replay of a replay is the origin, not the run named here.
    holder = (
        f"run {wt.parent.parent.name}, which holds that worktree,"
        if wt.parent.name == "worktrees"
        else "the run that holds that worktree"
    )
    print(
        f"replaying {story_key} from finished run {args.run_id} in a NEW replay run — run "
        f"{args.run_id} stays finished. The attempt is branch {task.branch} in its kept "
        f"worktree {wt}, HEAD {head[:12]} above baseline "
        f"{(task.baseline_commit or '')[:12]}, plus any uncommitted changes; the "
        f"replay re-verifies the worktree where it stands, and {holder} is held from "
        "cleanup until the replay run finishes. No dev "
        "session and no resolve agent run: the [verify] commands are replayed, then "
        "review follows policy and "
        f"the unit merges into target branch {target} on a pass",
        file=sys.stderr,
    )
    if args.resume is None and not _confirm(
        f"create a replay run for {story_key} from finished run {args.run_id} and resume it?"
    ):
        print("cancelled — nothing was created; the run is still finished")
        return 0
    profiles = _launch_profiles(pol, project)
    digest = _trusted_config_digest(pol, project, profiles=profiles)
    try:
        replay_dir = mint_replay_run(
            project=project,
            paths=paths,
            policy=pol,
            finished_run_dir=run_dir,
            story_key=story_key,
            expected_generation=task.generation,
            trusted_config_digest=digest,
            force=bool(args.force),
        )
    except ReplayError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    replay_id = replay_dir.name
    # From here a refused launch is the replay run's (`_journal_unaccepted_launch`).
    args.ctl_launch_run_id = replay_id
    print(
        f"minted replay run {replay_id} for {story_key} (replay of {args.run_id}) — "
        "verify replays on resume"
    )
    # From here the command drives the replay run, so a TUI-launched child refused
    # before accepting it journals there (`_journal_unaccepted_launch`), not into
    # the finished run.
    args.run_id = replay_id
    if args.resume is False:
        print(f"resume when ready: bmad-loop resume {replay_id}")
        return 0
    from .tui import launch  # import-safe: launch.py has no textual imports

    if launch.in_ctl_session():
        print(
            f"✓ resuming run {replay_id} in the background — "
            f"watch it in the TUI, or: bmad-loop attach {replay_id}"
        )
        launch.detach_client()
    return _resume_paused_run(project, replay_dir)


def _print_parked(parked: list[operatoractions.ParkedStory]) -> int:
    if not parked:
        print("no stories are awaiting operator actions")
        return 0
    print(f"{len(parked)} story/stories awaiting operator actions:\n")
    for p in parked:
        # `resumable` first, for the same reason `cmd_confirm` tests it first: an
        # interrupted confirmation drifts, so reading `drift()` alone would label
        # a story confirm will happily finish as NOT CONFIRMABLE.
        if p.resumable:
            suffix = "  — ALREADY SIGNED OFF: re-run confirm to advance the board"
        else:
            drift = p.drift()
            suffix = f"  — NOT CONFIRMABLE: {drift}" if drift else ""
        # `commit` is derived provenance and legitimately empty for a record not
        # yet in any commit (NO_VCS, or a crash before the park's commit landed)
        # — render nothing rather than a dangling "commit " fragment.
        provenance = f", commit {p.commit[:8]}" if p.commit else ""
        print(f"  {p.story_key} (parked {p.parked_at}{provenance}){suffix}")
        for i, action in enumerate(p.actions, 1):
            print(f"      {i}. {action}")
        # `is True`, not truthiness: None is a record that predates the field,
        # which owes nothing we know of and so shows nothing.
        if p.followup_review_recommended is True:
            print("      follow-up review recommended at park time: run it after confirming")
        print("")
    print("confirm one when its actions are done: bmad-loop confirm <story-key>")
    return 0


def _parked_checkouts(
    paths: bmadconfig.ProjectPaths, story: operatoractions.ParkedStory, pol: policy_mod.Policy
) -> multirepo.Records:
    """The code checkouts a workspace story's commands run in, now that its work has
    landed: the configured repositories its BMAD metadata names. Raises when that
    cannot be told, since a gate that ran nowhere would read as passed."""
    _, repos = multirepo.roots(paths.config_root, pol.workspace)
    if story.ticket:
        row = _confirm_ticket_tree(paths.project).find(story.ref).row
        names = multirepo.resolve_item(
            paths, pol.workspace, story.ref, epic=row.epic, entry_id=row.id or ""
        )
    else:
        names = multirepo.resolve_item(paths, pol.workspace, story.story_key)
    return {name: {"active": str(repos[name])} for name in names}


def _reverify(
    project: Path,
    cwd: Path,
    checkouts: Callable[[policy_mod.Policy], multirepo.Records] | None = None,
) -> str | None:
    """Re-run the project's deterministic verify commands, returning a failure
    reason or None when they all passed. ``project`` is where the policy is. In a
    workspace they run in the code repositories ``checkouts`` names, integration
    checks included, and not being able to name them is a failure.

    Deliberately NOT `verify_commands_outcome`: that classifies into the engine
    loop's vocabulary (retry/fixable/escalate), and a CLI confirm has no attempt
    budget and no repair session to dispatch — only "the flip proceeds" or "it
    does not". The environment-fault reading IS reused, so a missing binary reads
    as the operator's environment rather than as their story having regressed."""
    pol = policy_mod.load(_policy_path(project))
    records: multirepo.Records | None = None
    commands = pol.verify.commands
    if pol.workspace.enabled and checkouts is not None:
        try:
            records = checkouts(pol)
        except (verify.GitError, tickettree.TicketsError, OSError) as e:
            return f"cannot tell which code repositories to check: {e}"
        commands = multirepo.effective_commands(pol, records)
    if not commands:
        print("note: --reverify: no [verify] commands are configured — nothing to re-run")
        return None
    # The environment preflight (DW-523), same gate as every other composition:
    # a failed probe means the environment, not the story, so no command runs.
    probe = verify.run_environment_probes(pol, cwd)
    if probe.failed is not None:
        return (
            f"environment probe {probe.failed.command!r} failed ({probe.reason}) — the run "
            "environment, not the story; fix it and re-run"
        )
    print(f"re-running {len(commands)} verify command(s)...")
    env_fault_rc = pol.verify.env_fault_rc
    for result in (
        multirepo.commands(pol, records) if records else verify.run_verify_commands(pol, cwd)
    ):
        fault = verify.env_fault_reason(result, result.cwd or cwd, env_fault_rc=env_fault_rc)
        if fault is not None:
            if result.spawn_error is None and env_fault_rc and result.returncode == env_fault_rc:
                # The command RAN and said so on purpose; "could not run" would
                # misreport it (same order as verify's cause: spawn, then declared).
                return (
                    f"{result.shown!r} reported an environment fault "
                    f"(rc={result.returncode}, [verify] env_fault_rc)"
                )
            return f"{result.shown!r} could not run: {fault}"
        if verify._timed_out_leg(result):
            # Operator-facing, unlike the engine's neutral reason: naming the key
            # here is the point — only the operator decides the gate is slow.
            return (
                f"{result.shown!r} timed out after {pol.verify.command_timeout_min} min — "
                "raise [verify] command_timeout_min in policy.toml if this gate is "
                "legitimately this slow"
            )
        if result.returncode != 0:
            return f"{result.shown!r} failed (rc {result.returncode}):\n{result.output_tail}"
    print("  verify commands passed")
    return None


def _confirm_policy(project: Path) -> policy_mod.Policy | None:
    """The project's policy for ``confirm``, None when it cannot be read."""
    try:
        return policy_mod.load(_policy_path(project))
    except (policy_mod.PolicyError, OSError):
        return None


def _confirm_ticket_tree(project: Path) -> tickettree.TicketTreeLike:
    """The tree ``confirm`` marks a ticket park's plan through: the project's
    installed ``tickets.py``, unpinned — ``confirm`` runs outside any run, and the
    park record's plan path is the cross-check ``mark`` holds the write to."""
    return tickettree.TicketTree(project)


class _ConfirmMarkLog(Journal):
    """Where the ticket chokepoint's ``ticket-mark`` row goes during ``confirm``,
    which runs outside any run and so has no run journal: kept in memory (nothing
    is written), while the outcome itself is printed."""

    def __init__(self) -> None:  # no run dir: `confirm` writes no journal
        self.rows: list[dict[str, object]] = []

    def append(self, kind: str, **fields: Any) -> None:
        self.rows.append({"kind": kind, **fields})


def cmd_confirm(args: argparse.Namespace) -> int:
    """Complete a story parked at `awaiting-operator` once the human has carried
    out the external actions it owes (#335).

    Out of band by construction. The run that parked the story is long finished
    and its task is in a terminal phase with no legal transition, so this touches
    no run state at all — it writes the two things that DEFINE the story's
    completion (the spec and the board) and drops the park record that pointed at
    them. Nothing is re-driven: the agent-doable work was committed at park time,
    and re-running a session would redo finished work while the human's actions
    stayed outside the repo. `--reverify` is there for the case that matters —
    the external action may have changed what the tests see."""
    project = _project(args)
    pol = _confirm_policy(project)
    try:
        paths = bmadconfig.load_paths(
            project,
            want_tickets=pol is not None and pol.stories.source == worksource.SOURCE_TICKETS,
        )
    except bmadconfig.BmadConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if pol is not None and pol.workspace.enabled:
        project = paths.project  # park records travel with the documents repository
    parked = operatoractions.resolve(project, paths)
    if args.json:
        # Before any early return and before any prompt: --json IS the listing,
        # and nothing parked is a valid empty document, not a text line.
        machine.emit(confirm_document(parked))
        return 0
    if args.list:
        return _print_parked(parked)
    if not args.story_key:
        print(
            "error: specify a story key to confirm, or --list to see what is parked",
            file=sys.stderr,
        )
        return 2

    key = args.story_key
    story = next((p for p in parked if p.story_key == key), None)
    if story is None:
        print(
            f"error: {key} is not awaiting operator actions in this checkout. A park is "
            f"recorded under {operatoractions.RECORDS_REL.as_posix()}/ and travels with "
            f"the story's own commit, so if another machine's run parked it, pull the "
            f"branch that carries the park commit. `bmad-loop confirm --list` shows "
            f"what is parked here.",
            file=sys.stderr,
        )
        return 1
    if story.resumable:
        return _resume_confirmation(project, paths, args, story)
    drift = story.drift()
    if drift is not None:
        print(
            f"error: refusing to confirm {key}: {drift}. The park entry disagrees with the "
            f"committed state; `bmad-loop validate` reports the same drift. Nothing was "
            f"changed.",
            file=sys.stderr,
        )
        return 1
    spec = story.spec_path
    assert spec is not None  # drift() is non-None whenever the spec path is missing

    print(f"{key} owes {len(story.actions)} external action(s):\n")
    if args.yes:
        for i, action in enumerate(story.actions, 1):
            print(f"  {i}. {action}")
        print("")
    else:
        # Per action, not one blanket prompt: the whole failure this state exists
        # to prevent is a story marked done with some of its obligations quietly
        # unmet, and a single "all done? [y/N]" invites exactly that.
        for i, action in enumerate(story.actions, 1):
            if not _confirm(f"  {i}. {action}\n     done?"):
                print("cancelled — nothing was changed")
                return 0
        print("")

    if args.reverify:
        failure = _reverify(
            paths.config_root, paths.repo_root, partial(_parked_checkouts, paths, story)
        )
        if failure is not None:
            print(
                f"error: --reverify failed, so {key} was NOT confirmed: {failure}",
                file=sys.stderr,
            )
            return 1

    return _apply_confirmation(project, paths, story, spec)


def _resume_confirmation(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    args: argparse.Namespace,
    story: operatoractions.ParkedStory,
) -> int:
    """Finish a confirmation that was interrupted between its spec writes and its
    board write (see `ParkedStory.resumable`).

    Checked BEFORE the drift refusal, because to `drift()` this state looks like
    an ordinary stale entry ("its spec now says status: done") — so without this
    branch `confirm` refuses the one state re-running it exists to clear, and
    nothing else will ever drop the entry.

    Deliberately does NOT re-prompt and does NOT append a second audit section.
    The section already on disk IS the acknowledgment; asking again would have no
    honest meaning over a spec that already says `done`, and
    `append_operator_confirmation` accumulates rather than no-ops, so a second
    pass would have the audit trail claim two sign-offs for one event.

    `--reverify` still runs, because it is a gate the caller requested for THIS
    invocation rather than an acknowledgment of anything — its failure says "NOT
    advanced", since the confirmation itself already happened."""
    spec = story.spec_path
    assert spec is not None  # resumable requires a spec that read back as done
    left = (
        f"its plan is signed off and reads {story.spec_status}, but the park entry was"
        if story.ticket
        else "its spec is signed off and reads done, but the board and the park entry were"
    )
    print(
        f"{story.story_key} was already confirmed — {left} left behind. Finishing that; "
        f"you will not be asked to acknowledge anything again.\n"
    )
    if args.reverify:
        failure = _reverify(
            paths.config_root, paths.repo_root, partial(_parked_checkouts, paths, story)
        )
        if failure is not None:
            print(
                f"error: --reverify failed, so {story.story_key} was NOT advanced: {failure}",
                file=sys.stderr,
            )
            return 1
    return _land_confirmation(project, paths, story, spec, time.strftime("%Y-%m-%d"))


# Both refusals below land AFTER the audit section is on disk and both ask for a
# re-run, which appends a second one. Said out loud rather than left as a
# surprise: only the human can decide whether one sign-off should show as two.
_SECOND_SECTION_NOTE = (
    "Note: that re-run appends a SECOND `## Operator Confirmation` section — "
    "delete this one first if the audit trail should record a single sign-off."
)


def _apply_confirmation(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    story: operatoractions.ParkedStory,
    spec: Path,
) -> int:
    """Write the confirmation: spec audit section, spec status, board, park entry.

    Ordered so a failure part-way is recoverable rather than stranded. The audit
    section goes first because it is the only record of what happened outside the
    repo and it does not change any gate. The park entry is dropped LAST, so
    anything that raises before it leaves the story findable and the command
    re-runnable — see `ParkedStory.resumable` for the state that leaves behind.

    A repeat between the section and the status write is the one case that does
    NOT round-trip cleanly: `append_operator_confirmation` accumulates rather than
    no-ops (a genuinely repeated confirmation — a spec reverted to the park status
    and signed off again — is a real event the audit trail must not lose), so a
    re-run after a failure *here* appends a second section for one event. That is
    a known gap, not the deliberate case the writer's docstring describes.

    It is not only a crash window either: the refusals below both END by asking
    for exactly that re-run, so the duplicate is the ORDINARY outcome of taking
    their advice. Both therefore say so — an unmentioned second sign-off in an
    audit trail is worse than a mentioned one, and the human is the only one who
    can decide whether the first record should stay.

    Repair-write doctrine: these writes RAISE rather than degrade, and this
    asserts the resulting STATE rather than trusting a return value. `confirm` is
    about to declare a story finished; a skipped write it did not notice would
    make it declare that falsely. The commit alone is best-effort — the files are
    the state, git history is the record of it."""
    today = time.strftime("%Y-%m-%d")
    if not devcontract.append_operator_confirmation(
        spec, story.actions, date=today, confine_root=project
    ):
        # The one False the writer returns: the spec is gone since `resolve` read
        # it. Fatal here — the audit section is the ONLY record of the part of
        # this story that happened outside the repository, and there is nothing
        # left to write a status onto either.
        print(
            f"error: {spec} disappeared before {story.story_key} could be confirmed — "
            f"nothing was changed and the park entry has been left in place.",
            file=sys.stderr,
        )
        return 1
    if story.ticket:
        # A ticket plan's status is written only by the ticket chokepoint: the
        # `confirm` mark is the landing half's, which a resume re-enters too.
        return _land_confirmation(project, paths, story, spec, today)
    try:
        frontmatter.set_frontmatter_status(spec, "done", confine_root=project)
    except frontmatter.FrontmatterWriteError as e:
        print(
            f"error: {spec} carries a status this cannot rewrite, so {story.story_key} "
            f"was NOT confirmed: {e}. The audit section was appended; the board and the "
            f"park entry are untouched, so re-run `bmad-loop confirm {story.story_key}` "
            f"once the frontmatter is repaired. {_SECOND_SECTION_NOTE}",
            file=sys.stderr,
        )
        return 1
    # Read the FILE back, not the writer's return: `set_frontmatter_status`
    # returns False for "nothing to change" as well as for "already there", and
    # this is about to declare the story done. It also covers what no return
    # value can — an `atomic_replace` that landed somewhere else, a shape nobody
    # enumerated, a concurrent writer. Symmetric with the board half below, which
    # has always read itself back via `landed`.
    if frontmatter.status_of(frontmatter.read_frontmatter(spec)) != "done":
        print(
            f"error: {spec} still does not read status: done, so {story.story_key} was "
            f"NOT confirmed. The audit section was appended; the board and the park "
            f"entry are untouched. {_SECOND_SECTION_NOTE}",
            file=sys.stderr,
        )
        return 1
    return _land_confirmation(project, paths, story, spec, today)


def _land_confirmation(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    story: operatoractions.ParkedStory,
    spec: Path,
    today: str,
) -> int:
    """The half of a confirmation that lives OUTSIDE the spec: advance the board,
    drop the park record, commit the set.

    Split out because it is exactly what an interrupted confirmation still owes.
    The spec half is already on disk in that case — audit section appended, status
    at `done` — and re-running it would append a second section for one event, so
    the resume path enters here instead of at :func:`_apply_confirmation`.

    A board row the writer refuses (``SprintStatusWriteRefused``) and one that
    otherwise did not reach ``done`` both exit 1 with the park entry kept, so a
    re-run after the operator repairs the board resumes here.

    A ticket park has no board: its plan is marked instead
    (:func:`_mark_ticket_confirmed`), and the commit carries the record's
    deletion and — when the code checkout tracks the store — the plan
    (:func:`_confirmed_plan_operands`)."""
    if story.ticket:
        target = _mark_ticket_confirmed(paths, story, spec)
        if target is None:
            return 1
        files = _confirmed_plan_operands(project, story, spec)
        return _commit_confirmation(project, paths, story, files, f"plan is {target}")
    # The sole write path to the board, and an ordinary FORWARD move:
    # `awaiting-operator` sits immediately below `done` in STATUS_ORDER, so
    # confirming needs no exception to never-regress. Idempotent at `done`, which
    # is what lets a resume run it after a human fixed the board by hand.
    try:
        landed = sprintstatus.advance(paths.sprint_status, story.story_key, "done", now=today)
    except sprintstatus.SprintStatusWriteRefused as e:
        # The row is there and the writer cannot rewrite its shape (#842): name the
        # repair, and keep the park entry so the re-run below finishes the job.
        print(
            f"error: {spec} was updated but the board write was refused: {e}\n"
            f"The spec is already correct and signed off, and the park entry has been "
            f"left in place: after fixing that row, re-run "
            f"`bmad-loop confirm {story.story_key}` to finish without acknowledging "
            f"anything twice.",
            file=sys.stderr,
        )
        return 1
    if landed != "done":
        print(
            f"error: {spec} was updated but {paths.sprint_status} did not advance "
            f"{story.story_key} to done (it reads {landed!r}). Fix the board by hand, then "
            f"re-run `bmad-loop confirm {story.story_key}` — the spec is already correct "
            f"and signed off, and the park entry has been left in place, so the re-run "
            f"finishes what is left without asking you to acknowledge anything twice.",
            file=sys.stderr,
        )
        return 1
    # A GITIGNORED board is left OUT of the list rather than handed over and
    # forgiven (#577). `commit_paths` forces every operand literal, so `git add`
    # refuses an ignored one with rc 1 — and refuses the whole operand list with
    # it, staging nothing — which the swallow below then turns into a silent loss
    # of the other two. That is right for the board (a file git will not track has
    # no commit to ride; the status on disk is the value) and wrong for the spec
    # and the record, whose deletion in particular MUST land per the #356 note
    # in `_commit_confirmation`. #350's board carry makes a gitignored board an
    # ordinary shape, so this is the common park's exit and not an exotic one.
    try:
        board_ignored = verify.path_ignored(paths.repo_root, paths.sprint_status)
    except verify.GitError:
        board_ignored = False  # uncertainty keeps the board in: the older behavior
    files = [spec] if board_ignored else [spec, paths.sprint_status]
    return _commit_confirmation(project, paths, story, files, "spec and board are done")


def _mark_ticket_confirmed(
    paths: bmadconfig.ProjectPaths, story: operatoractions.ParkedStory, spec: Path
) -> str | None:
    """Mark a confirmed ticket park's plan through the ticket chokepoint: reason
    ``confirm``, to ``done`` under ``[tickets] mark_done = "auto"``, else to
    ``built`` for a person to accept. ``mark`` clears the plan's ``blocked_*``
    fields, holds the write to the record's plan, and reads it back; a plan
    already at the target (an interrupted confirmation) is a no-op. Returns the
    target, or None after printing why nothing was marked — the park entry stays,
    so a re-run finishes the job."""
    pol = _confirm_policy(paths.config_root)
    if pol is None:
        print(
            f"error: cannot read {_policy_path(paths.config_root)}, so whether {story.story_key} "
            f"lands done or built (`[tickets] mark_done`) is unknown — its plan was NOT "
            f"marked and the park entry has been left in place. Repair the policy, then "
            f"re-run `bmad-loop confirm {story.story_key}`. {_SECOND_SECTION_NOTE}",
            file=sys.stderr,
        )
        return None
    target = "done" if pol.tickets.mark_done == "auto" else "built"
    try:
        _confirm_ticket_tree(paths.project).mark(
            story.ref, target, reason="confirm", expected_plan=spec, journal=_ConfirmMarkLog()
        )
    except tickettree.TicketsError as e:
        print(
            f"error: marking ticket {story.ref} {target} failed (tickets.py {e.kind}: {e}), so "
            f"{story.story_key} was NOT confirmed. The audit section was appended to {spec}; "
            f"the plan and the park entry are untouched. Fix the ticket tree, then re-run "
            f"`bmad-loop confirm {story.story_key}`. {_SECOND_SECTION_NOTE}",
            file=sys.stderr,
        )
        return None
    return target


def _confirmed_plan_operands(
    project: Path, story: operatoractions.ParkedStory, spec: Path
) -> list[Path]:
    """The confirm commit's operands for a ticket's marked plan, by store layout:
    ``[spec]`` when the code checkout tracks the store (T1, or no initiative to
    classify), else nothing. A store with its own repository (T3/T4) gets the plan
    committed there first, through :class:`~bmad_loop.ticketstore.StoreCommitter`;
    an unversioned store (T2/T6) has nothing to commit. Handed to the code
    repository, a store plan is skipped as outside it (T4) or fails ``git add`` as
    ignored (T2/T3) — sinking the record's deletion with it.

    A store that cannot be classified or committed is warned about on stderr and
    left out: the mark already landed, so ``confirm`` still finishes."""
    try:
        tpaths = bmadconfig.load_paths(project, want_tickets=True)
    except bmadconfig.BmadConfigError as e:
        return _plan_left_uncommitted(
            spec, f"cannot read the BMAD config to classify the ticket store: {e}"
        )
    # `none`: only the layout matters here; worktree isolation's extra refusals are
    # about arming a run, and `confirm` arms none.
    result = ticketstore.assess_store(tpaths, "none")
    if result is None:
        return [spec]
    if isinstance(result, ticketstore.StoreRefusal):
        # The code, not the refusal text: that text is a run-arming refusal
        # (`STORE_TOPOLOGY_CALLERS`), and `confirm` only needs to say why it stopped.
        return _plan_left_uncommitted(
            spec, f"the ticket store layout is refused: {result.code} at {result.path}"
        )
    if result.per_worktree():
        return [spec]
    if result.store_repo is None:
        return []
    committer = ticketstore.StoreCommitter(result.store_repo, tpaths.repo_root)
    try:
        commit = committer.commit(
            story.story_key, [spec], f"chore(operator): confirm {story.story_key}"
        )
    except ticketstore.StoreCommitError as e:
        return _plan_left_uncommitted(spec, str(e))
    if commit.foreign:
        return _plan_left_uncommitted(
            spec, f"the store's index holds a staged version of {', '.join(commit.foreign)}"
        )
    return []


def _plan_left_uncommitted(spec: Path, why: str) -> list[Path]:
    """Warn that a confirmed plan's mark landed uncommitted; no operands."""
    print(
        f"warning: {spec} was marked but not committed ({' '.join(why.split())}) — "
        "commit it in its ticket store by hand.",
        file=sys.stderr,
    )
    return []


def _commit_confirmation(
    project: Path,
    paths: bmadconfig.ProjectPaths,
    story: operatoractions.ParkedStory,
    files: list[Path],
    landed: str,
) -> int:
    """Drop the park record and commit ``files`` with the record's deletion: the
    shared tail of a board and a ticket confirmation."""
    # Resolve the record path BEFORE dropping it: the drop unlinks the file, and
    # a committed record's deletion must ride the confirm commit (#356) — the
    # record arrived in the park's commit, so leaving its removal uncommitted
    # would dirty the tree the next run's preflight refuses. `commit_paths`
    # skips the path when no record was ever committed (a legacy-index park).
    record = operatoractions.record_path(project, story.story_key)
    operatoractions.drop(project, story.story_key)
    # THE PUBLISHABLE-TARGET GUARD (DW-237), per operand and before any git runs.
    # `commit_paths` forces every operand LITERAL, so an operand replaced by a
    # DIRECTORY is handed to `git add` as a pathspec and staged RECURSIVELY —
    # an unrelated tree published under this `chore(operator):` message.
    # Family `"store"` at all three: the family names the validation POLICY, not
    # the file's role, and a spec, a board and a park record all want exactly
    # "a regular file is there" and nothing about their bytes.
    # PER OPERAND, like `decisions.apply_pre_answer`'s GATE TWO: a dropped one must
    # not sink its siblings, which is the whole point of the `board_ignored` drop
    # this joins.
    operands: list[Path] = [*files, record]
    survivors: list[Path] = []
    for path in operands:
        # The SAME resolve-then-guard the four carries take, imported rather than
        # re-spelled: one rule, one place it can drift from. Its resolve fold matters
        # here too — an operand `confirm` cannot even NAME must not be handed to git.
        refusal = _publication_refusal(path, "store")
        if refusal is None or refusal[0] == "target-absent":
            # An ABSENT operand STAYS (#356): `record` was unlinked by the drop a few
            # lines above, and its DELETION is exactly what must ride this commit —
            # `commit_paths` keeps a missing-but-TRACKED path for that reason and
            # drops one git has never seen. Only a present-but-wrong-TYPE or
            # unreadable operand is a hazard to git, and only those are dropped.
            survivors.append(path)
            continue
        cause, error = refusal
        # ONE collapsed line per dropped operand: git's own text is multi-line
        # where this prints on one, and the operator needs the full path (not the
        # basename a journal row carries) to find what is sitting there.
        detail = "" if error is None else f": {' '.join(error.split())}"
        print(
            f"warning: {path} was left out of the {story.story_key} confirm commit "
            f"({cause}){detail} — the confirm's on-disk change landed before the path "
            f"took this shape; inspect it and commit it by hand once the path is repaired.",
            file=sys.stderr,
        )
    if survivors:
        # An empty list spawns no git at all, rather than handing `commit_paths`
        # nothing and letting it decide what that means.
        try:
            verify.commit_paths(
                paths.repo_root,
                f"chore(operator): confirm {story.story_key}",
                survivors,
            )
        except verify.GitError:
            pass  # files are written; git history is best effort (as `decisions`)
    print(f"✓ {story.story_key} confirmed — {landed}")
    if story.followup_review_recommended is True:
        # The park skipped the pass; the now-done (or built) spec is one the build
        # skill routes to a fresh review, which a parked spec is not.
        # Named as the review session would spell it (a pre-rename project still
        # drives `bmad-dev-auto`); an unreadable policy leaves it generic.
        target = story.spec_path if story.spec_path is not None else "the story's spec"
        pol = _confirm_policy(paths.config_root)
        skill = "the build skill" if pol is None else _dev_skill_for_role(pol, paths, "review")
        print(
            f"  follow-up review still owed: invoke {skill} on {target} "
            "(it routes a done or built spec to a fresh review pass)"
        )
    return 0


def cmd_decisions(args: argparse.Namespace) -> int:
    """Answer deferred-work decisions earlier sweeps left unanswered (skipped by
    an unattended sweep, or an interactive one that was abandoned). Answers are
    recorded so the next sweep acts on them without re-asking."""
    from .sweep import DecisionPrompter

    project = _project(args)
    try:
        paths = bmadconfig.load_paths(project)
        pending = decisions.pending_missed_decisions(project, paths)
    except bmadconfig.BmadConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    # The OBSERVATION arm's evidence, surfaced HERE because it cannot be surfaced
    # where the degrade happens (DW-146). `pending_missed_decisions` reads the
    # ledger through `read_for_observation` and discards the fault, because no
    # journal is reachable from a module-level function handed only a project path
    # — so an unreadable ledger yields no open ids and this command would print
    # "no unanswered decisions from past sweeps" and exit 0. That is indisputably
    # the WRONG silence: the answer is not "nothing is pending", it is "nothing
    # could be read". The contract says an observation site degrades with an
    # attributed fault, and for this one the operator's own terminal is the only
    # place the attribution can land. Same probe the helper runs, so the two
    # cannot disagree about whether the file is readable.
    #
    # stderr, never stdout: `--json` promises exactly one document on stdout, and
    # a note there would corrupt the contract for every machine consumer. Exit
    # stays 0 for the same reason `_sweep_dry_run` does NOT — nothing here is
    # fabricated, the empty listing is honest once the note explains it, and an
    # operator answering an unrelated decision must not be blocked by a ledger
    # this command was not asked to repair.
    _, ledger_fault = deferredwork.read_for_observation(paths.deferred_work)
    if ledger_fault is not None:
        print(
            f"note: {paths.deferred_work} cannot be read ({ledger_fault}) — "
            "no pending decisions could be resolved from it",
            file=sys.stderr,
        )
    # Same reasoning for the run listing the triage caches are read from (DW-468):
    # a run dir that cannot be read contributes no decisions, and says so here.
    _, listing_fault = runs.list_run_dirs(project)
    if listing_fault is not None:
        print(
            f"note: run listing incomplete ({listing_fault}) — "
            "decisions from those runs' triage could not be read",
            file=sys.stderr,
        )
    if args.json:
        # Before the empty-set early return (nothing pending is a valid empty
        # document, not the text line), and regardless of --list: --json *is*
        # the listing. It cannot fall through to the prompter, which reads stdin
        # and prints per-answer progress — neither survives a pure document.
        machine.emit(decisions_document(pending))
        return 0
    if not pending:
        print("no unanswered decisions from past sweeps")
        return 0
    if args.list:
        print(f"{len(pending)} unanswered decision(s) from past sweeps:\n")
        for d in pending:
            print(f"  {d.id}: {d.question}")
            for opt in d.options:
                rec = "  (recommended)" if opt.key == d.recommendation else ""
                print(f"      [{opt.key}] {opt.label} — {opt.effect}{rec}")
            print("")
        print("answer them interactively: bmad-loop decisions")
        return 0
    prompter = DecisionPrompter()
    print(f"{len(pending)} unanswered decision(s) — your answers carry into the next sweep:")
    today = time.strftime("%Y-%m-%d")
    for decision in pending:
        option = prompter.ask(decision)
        try:
            result = decisions.apply_pre_answer(
                project, decision, option, date=today, listed_ledger=paths.deferred_work
            )
        except (
            OSError,
            bmadconfig.BmadConfigError,
            ValueError,
            runs.StateRootError,
            deferredwork.LedgerReadError,
        ) as e:
            # What this buys is the `{decision.id}` in the message, and only
            # that: `main`'s tail catches BmadConfigError by name and everything
            # else through a bare `except Exception`, so none of these ever
            # reached argparse as a traceback, and the exit code is 1 either way.
            # The loop is what makes attribution worth a handler — it has already
            # printed an outcome line per answered decision, and a bare
            # `error: <msg>` after them does not say which one did not land.
            #
            # The inventory: OSError covers the ledger and store writes and the
            # ledger lock's own acquisition (#286/#469). StateRootError is that
            # lock's other failure — deriving its state-root sidecar from an
            # environment that names no usable root — and it is NOT an OSError, so
            # leaving it out would let it fall through to `main`'s bare tail and
            # lose the attribution this handler exists for. ValueError is the
            # ledger writers' `date` precondition, unreachable from the strftime
            # above and here for the same reason as the TUI's copy of this call.
            # BmadConfigError is the reachable one:
            # `apply_pre_answer` re-reads the BMAD config on every call and
            # `prompter.ask` blocks on the human in between, so a config removed
            # or broken mid-prompt raises here even though the read at the top of
            # this command succeeded. Leaving it out gave the likelier failure the
            # worse message.
            #
            # LedgerReadError is the SAME reachable shape as BmadConfigError, and it
            # is here for the same reason (DW-146). `prompter.ask` blocks on the
            # human, so a ledger that goes undecodable while the prompt is open
            # raises out of `record_decision`'s locked `read_for_write` — the exact
            # failure this tuple used to catch as a bare `ValueError`, back when the
            # codec error escaped untyped. Retyping it to a plain `Exception` is what
            # dropped it out of this handler; naming it puts it back, so the
            # attribution this arm exists for is not lost to the contract that made
            # the fault attributable. Its `LedgerReadFault` subclass also covers
            # OS metadata/text-read failures since DW-279.
            print(f"error: could not record {decision.id}: {e}", file=sys.stderr)
            return 1
        if option.effect == "close":
            outcome = "closed now"
        elif option.effect == "build":
            outcome = "queued — the next sweep will build it"
        else:
            outcome = "kept open (recorded)"
        if not result.recorded:
            # Replace success claims with what apply_pre_answer actually persisted.
            # This later probe is only diagnostic: paths predates the prompt and
            # may differ from the writer's reloaded config. A probe fault must not
            # turn a completed non-write into a failed walk.
            #
            # The probe is the observation reader, not `is_file()` inside a
            # `try/except OSError` (DW-282): `is_file()` answers False for a
            # refused ledger on Python 3.14 — it suppresses every OS error there —
            # so the fault never reached the `except` and a ledger sitting in
            # place, unreadable, was reported as GONE, the sentence that says every
            # `decision:` line already written went with it. The reader never
            # raises: absence is its own `(None, None)` answer, and a refused ledger
            # is an attributed fault on every interpreter, which keeps the
            # "ledger state unavailable" wording.
            #
            # `observe_ledger`, not `read_for_observation`: this sentence says
            # whether the FILE is there, and the text-only reader folds a present
            # 0-byte ledger into the same `""` as a missing one, so testing the
            # text reported a ledger that exists and holds no entry as GONE — the
            # sentence that tells the operator every `decision:` line already
            # written went with it (PR #794 review). `None` is absence; `""` is a
            # present, empty ledger, which the recorder reached and found no entry
            # in, the same news as any other missing entry.
            outcome = "no decision line was written"
            text, fault = deferredwork.observe_ledger(paths.deferred_work)
            if fault is not None:
                outcome += "; ledger state unavailable"
            elif text is None:
                outcome += ": the ledger file is gone"
            else:
                outcome += ": the ledger holds no entry for this id"
            if option.effect != "close":
                outcome += "; your answer was saved to the pre-answer store"
        # A written operand that could not be published, in either of its two
        # lanes: REFUSED before any git ran (DW-209/213), or FAILED once git ran
        # and answered `GitError` (DW-225/226 — an operand in no repository, a
        # gitignored path). Separate from the non-write above and reportable on TOP
        # of a successful record: the operand list is already gated on what the
        # call wrote, so either lane means an answer that really landed on disk is
        # missing from git history. Neither is an error — the exit code, the walk
        # and the outcome wording above are all unchanged by both.
        note = result.publish_note()
        if note is not None:
            outcome += f"; {note}"
        print(f"  {decision.id}: {outcome}")
    print("\nrun `bmad-loop sweep` to act on any builds.")
    return 0


def _sweep_options_line(run_dir: Path, state: RunState) -> str:
    """The text-status line naming a sweep run's effective options (#815).

    `policy_snapshot` alone reads as the enforced cap, but a launch override in
    `sweep.json` wins over it (`resolve_sweep_override`, as `SweepEngine.__init__`
    applies it). The policy half comes from the run's snapshot, never live
    policy.toml: the engine loads policy once, and resume re-stamps the snapshot
    to the policy it reloads. `sweep.json` is read the way resume reads it —
    bounded, version-checked and digest-bound — but status only observes, so a
    refusal degrades to "unverifiable" rather than failing the command."""
    version = state.sweep_options_version
    try:
        runsetup.validate_sweep_options_version(version)
        current = version == runsetup.SWEEP_OPTIONS_VERSION
        options = runsetup.load_sweep_resume_options(
            run_dir,
            required=version >= runsetup.SWEEP_OPTIONS_VERSION,
            expected_digest=state.sweep_options_digest if current else None,
        )
        runsetup.validate_sweep_options_binding(version, state.sweep_options_digest, options)
    except runsetup.SweepOptionsError as exc:
        return f"sweep options: unverifiable — {exc}"
    if options.digest is None:
        # The legacy loader's tolerant empty shape: no readable sweep.json, so the
        # launch overrides were never recorded (resume would run on policy alone).
        return "sweep options: unknown — legacy run with no readable sweep.json"
    raw_policy = state.policy_snapshot.get("sweep")
    snapshot: dict[str, Any] = raw_policy if isinstance(raw_policy, dict) else {}
    parts: list[str] = []
    for key in SWEEP_OVERRIDE_KEYS:
        override = options.values.get(key)
        from_policy = snapshot.get(key)
        if override is None and from_policy is None:
            parts.append(f"{key} unknown (no override; not in the policy snapshot)")
            continue
        value = json.dumps(resolve_sweep_override(override, from_policy))
        if override is None:
            source = "policy"
        elif from_policy is None:
            source = "override"
        else:
            source = f"override; policy {json.dumps(from_policy)}"
        parts.append(f"{key} {value} ({source})")
    if options.only_ids is not None:
        parts.append(f"only {','.join(options.only_ids)}")
    if options.min_severity is not None:
        parts.append(f"min_severity {options.min_severity}")
    legacy = " [legacy options format]" if version == 0 else ""
    return f"sweep options: {', '.join(parts)}{legacy}"


def _latest_run_dir(project: Path) -> Path | None:
    """:func:`runs.latest_run_dir` for a command that falls back to the newest run,
    with the listing fault on stderr (DW-468): over an unreadable runs dir the
    "no runs found" that follows is not the answer, and over an unreadable run
    dir the pick is only the newest readable run."""
    run_dir, fault = runs.latest_run_dir(project)
    if fault is not None:
        print(f"warning: run listing incomplete: {fault}", file=sys.stderr)
    return run_dir


def cmd_status(args: argparse.Namespace) -> int:
    project = _project(args)
    if args.run_id:
        try:
            run_dir = runs.resolve_run_dir(project, args.run_id)
        except runs.RunRefError as e:
            print(str(e), file=sys.stderr)
            return 1
    else:
        run_dir = _latest_run_dir(project)
    if run_dir is None or not (run_dir / "state.json").is_file():
        print("no runs found", file=sys.stderr)
        return 1
    state = load_state(run_dir)
    # A pending graceful stop is not in state.json (it's the control file + a live
    # engine), so derive it here and hand it to the builder / text branch. Order the
    # `and` so the cheap file read gates the engine_liveness probe: skip it when the
    # run is already concluded or no request is on disk. The mode check is exact —
    # a lodged `mode: hard` request is a stop in flight, not a *graceful* stop
    # pending, and reporting it as one would promise an operator the current item
    # still finishes. Absent and hard both read False here; only "graceful" is True.
    graceful_pending = (
        not (state.finished or state.paused or state.stopped or state.crashed)
        and runs.read_stop_request_mode(run_dir) == "graceful"
        and runs.engine_liveness(run_dir) != "dead"
    )
    if args.json:
        machine.emit(status_document(state, graceful_stop_pending=graceful_pending))
        return 0
    kind = f" [{state.run_type}]" if state.run_type != "story" else ""
    print(f"run {state.run_id}{kind}  started {state.started_at}")
    if state.worker_of:
        print(f"worker of run {state.worker_of} (slot {state.worker_slot})")
    if state.finished:
        print("status: finished")
    elif state.paused:
        print(f"status: PAUSED ({state.paused_stage}) — {display_pause_reason(state)}")
    elif graceful_pending and state.is_coordinator():
        # a coordinator finishes its running worker runs, not one "current item"
        print("status: in progress — graceful stop pending (will stop after in-flight work)")
    elif graceful_pending:
        print("status: in progress — graceful stop pending (will stop after the current item)")
    else:
        print("status: in progress (or interrupted)")
    # Parallel fan-out: printed only for a coordinator (max_parallel > 1 or any
    # worker record) or a drain, so a serial run's text is unchanged.
    max_parallel = state.max_parallel_snapshot()
    if max_parallel > 1 or state.workers:
        in_flight = state.in_flight_keys()
        keys = f" — {', '.join(in_flight)}" if in_flight else ""
        print(f"parallel: {len(in_flight)}/{max_parallel} in flight{keys}")
    if state.draining:
        print(
            f"draining: {state.draining.get('reason')} "
            f"(triggered by {state.draining.get('trigger_unit')}) — admitting no new units"
        )
    # #958: a story left escalated behind a run that reads as not paused — the
    # same predicate as resolve's admission, so the hint never names a refusal.
    for key in cleared_pause_escalation_keys(state):
        print(f"escalated: story '{key}' awaiting resolve — bmad-loop resolve {state.run_id}")
    if state.run_type == "sweep":
        print(_sweep_options_line(run_dir, state))
    if state.sweeps_refused:
        detail = ", ".join(f"{trigger} ({why})" for trigger, why in state.sweeps_refused.items())
        print(f"auto-sweep not run: {detail} — deferred work is untouched")
        print("  run `bmad-loop sweep` with a clean worktree")
    raw_total, weighted_total, weight = run_token_totals(state)
    if raw_total:
        print(
            f"tokens: {weighted_total:,} weighted "
            f"({raw_total:,} raw incl. cache reads, cache_read_weight {weight})"
        )
    for key, task in state.tasks.items():
        raw = task.tokens.total
        # Gate on raw (does this task have ANY tokens?), never on weighted: with
        # cache_read_weight = 0 a cache-read-only task weighs 0 but has nonzero
        # raw, and must render "0", not "-" — "-" means no tokens at all, i.e.
        # missing data. Mirrors tui/screens/dashboard.py. Do not "simplify" this
        # to `if weighted` now that weighted is the displayed value.
        tokens = f"{task.tokens.weighted_total(weight):,}t ({raw:,} raw)" if raw else "-"
        extra = task.defer_reason or task.repo_summary() or task.commit_sha or ""
        if task.preserve_ref:
            extra = f"{extra} [{task.preserve_ref}]".lstrip()
        worker = state.workers.get(key)
        if worker is not None:
            # the coordinator's record of the worker run building this unit
            rid = worker.get("run_id")
            ref = runs.short_ref(rid) if isinstance(rid, str) else str(rid)
            extra = f"{extra} [slot {worker.get('slot')} {ref} {worker.get('state')}]".lstrip()
        # The story's uncharged usage-limit relaunches (#959), only when nonzero
        # — why dev×N / review×N can exceed their caps. Same `↻N` glyph and
        # nonzero gate as the TUI counter cell (tui/screens/dashboard.py
        # _counter_cell, not importable here: the TUI is an optional extra).
        relaunched = f" ↻{task.usage_relaunches}" if task.usage_relaunches > 0 else ""
        # Engine-recorded worked time, as banked in state.json (no live stretch:
        # this is a snapshot), in the TUI `time` cell's format; omitted for a
        # task whose time was never tracked.
        worked = (
            f" worked {worked_cell(task.worked_s, task.restart_worked_s)}"
            if task.worked_s is not None
            else ""
        )
        # 17 = len("awaiting-operator"), the longest phase label; a narrower
        # field does not truncate, it shifts every following column on that one
        # row, which reads as corrupt output rather than as a long status.
        print(
            f"  {key:40s} {phase_label(task.phase):17s} dev×{task.attempt} review×{task.review_cycle}"
            f"{relaunched} {tokens}{worked} {extra}"
        )
    _STATUS_PRINTERS[worksource.resumed_traits_for(state.source).name](state, project)
    try:
        missed = decisions.pending_missed_decisions(project)
        if missed:
            print(
                f"deferred-work decisions awaiting an answer: {len(missed)} (bmad-loop decisions)"
            )
    except bmadconfig.BmadConfigError:
        pass
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    project = _project(args)
    infos, fault = runs.discover_runs(project)  # oldest first
    if args.json:
        machine.emit(list_document(infos, listing_fault=fault))
        return 0
    if fault is not None:
        # DW-468: an unreadable runs dir (or run dir) is not "no runs".
        print(f"warning: run listing incomplete: {fault}", file=sys.stderr)
    if not infos:
        if fault is None:
            print("no runs found")
        return 0
    print(f"{'REF':6} {'TYPE':6} {'STATUS':10} RUN ID")
    for top, children in runs.nest_worker_runs(infos):
        # an orphan worker (its coordinator is not listed) stays top level
        orphan = f" (worker of {top.worker_of})" if top.worker_of else ""
        print(
            f"{runs.short_ref(top.run_id):6} {top.run_type:6} {top.status:10} {top.run_id}{orphan}"
        )
        for ri in children:
            print(
                f"{runs.short_ref(ri.run_id):6} {ri.run_type:6} {ri.status:10}"
                f"   └ {ri.run_id} (worker slot {ri.worker_slot})"
            )
    return 0


def _note_superseded_ctl_for_attach(
    project: Path, where: str = "this run's window may be there"
) -> None:
    """After "nothing to attach" (or "no runs found", whose runs may have been
    archived while their windows stay parked, with a ``where`` that names no
    run): name each pre-upgrade control session still standing in this
    project's registry (#733), with the command that attaches to it, because a
    run window parked there is one attach cannot see.

    Named, not adopted. attach, stop and the parked-window sweep address
    ``runs.ctl_session_for`` only (see ``runs.is_ctl_session_name``); finding
    a window here would land the operator in a session `stop` cannot then
    close the window of, and a decision answered there would hand its client
    back to nowhere. So the operator is pointed at it and the session ends when
    they end it (`cleanup` prints how).

    The verb is the one attach itself would run here: inside a multiplexer
    client a nested attach is refused, so the backend switches the client
    instead (``attach_target_argv``). A listing that could not be taken is said,
    not passed off as "no such session" after "nothing to attach".

    A paste-ready command only on psmux (``_is_psmux``); another backend's
    session is named without one, and so is a name a run may
    own (``runs.superseded_ctl_may_be_run``, #915)."""
    from .adapters.multiplexer import MultiplexerError, get_multiplexer

    def _fault(msg: str) -> None:
        print(
            f"note: could not check this project's registry for a pre-upgrade control "
            f"session: {msg}",
            file=sys.stderr,
        )

    try:
        mux = get_multiplexer()
        stale = runs.superseded_ctl_sessions(project, mux, on_fault=_fault)
    except MultiplexerError as exc:
        _fault(str(exc))
        return
    psmux = _is_psmux(mux)
    for name in stale:
        if runs.superseded_ctl_may_be_run(
            project, name, mux, on_fault=lambda msg: print(f"note: {msg}", file=sys.stderr)
        ):
            # #915: no attach command into what may be a run's own session.
            print(
                f"note: pre-upgrade control session {name} is still running in this "
                f"project's registry, and attach does not look inside it; {_MAY_BE_RUN} "
                "and no command is printed for it",
                file=sys.stderr,
            )
            continue
        how = where
        if psmux:
            verb = mux.attach_target_argv(f"={name}")[1]
            how += ": " + _psmux_command(mux.registry_root(), f"{verb} -t '={name}'")
        print(
            f"note: pre-upgrade control session {name} is still running in this "
            f"project's registry, and attach does not look inside it; {how}",
            file=sys.stderr,
        )


def cmd_attach(args: argparse.Namespace) -> int:
    from .tui import launch  # import-safe: launch.py has no textual imports

    project = _project(args)
    if args.run_id:
        try:
            run_dir = runs.resolve_run_dir(project, args.run_id)
        except runs.RunRefError as e:
            # The run dir may be archived or cleaned while its window stays
            # parked in a pre-upgrade control session (#915).
            print(str(e), file=sys.stderr)
            _note_superseded_ctl_for_attach(project, "a run's window may be there")
            return 1
    else:
        run_dir = _latest_run_dir(project)
    if run_dir is None:
        print("no runs found", file=sys.stderr)
        _note_superseded_ctl_for_attach(project, "a run's window may be there")
        return 1
    story = getattr(args, "story", None)
    if story:
        # A parallel run's unit builds in its own worker run (own session):
        # resolve it from the coordinator's worker record, then attach there.
        try:
            state = load_state(run_dir)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(
                f"run {run_dir.name}: cannot read its state: {type(e).__name__}: {e}",
                file=sys.stderr,
            )
            return 1
        try:
            run_dir = runs.worker_run_for_story(project, state, story)
        except runs.RunRefError as e:
            print(str(e), file=sys.stderr)
            return 1
    # A ctl listing that could not be read is said, then the attach carries on
    # to the agent session rather than failing on a window it could not check.
    ctl_faults: list[str] = []

    def ctl_fault(msg: str) -> None:
        ctl_faults.append(msg)
        print(f"warning: could not check the run's control window: {msg}", file=sys.stderr)

    plan, unproven = launch.attach_plan(project, run_dir.name, on_fault=ctl_fault)
    if unproven:
        # A window under this run's name was refused for an empty tag (#750):
        # say so before attaching elsewhere — or reporting nothing — so the
        # refusal is not mistaken for an absence. Before the attach, which takes
        # over the terminal.
        notice = launch.unproven_ctl_window_notice(project, run_dir.name, unproven)
        print(f"warning: {notice}", file=sys.stderr)
    if plan is None:
        if not ctl_faults:
            # Not after a ctl fault: "nothing to attach" would claim the
            # unchecked ctl window absent (#750). The warning above stands.
            if story:
                print(
                    f"nothing to attach for story {story} (worker run {run_dir.name})",
                    file=sys.stderr,
                )
            else:
                print(f"nothing to attach for run {run_dir.name}", file=sys.stderr)
            _note_superseded_ctl_for_attach(project)
        return 1
    argv, return_window = plan
    # Record where to send the client once the sweep finishes this cycle's
    # decisions (see launch.return_attached_client), so answering them hands the
    # terminal back instead of stranding the user in the orchestrator window.
    # Backend-honest inside-the-multiplexer probe: current_return_target() is
    # None outside, so a resolvable own pane means "switch the client back
    # here", anything else means a throwaway client was attached and must
    # detach.
    if return_window is not None:
        ret = launch.current_return_target()
        if ret is not None:
            launch.set_return_pane(return_window, ret)
        else:
            launch.set_return_pane(return_window, launch.RETURN_DETACH)
    return subprocess.call(argv)


def cmd_stop(args: argparse.Namespace) -> int:
    project = _project(args)
    try:
        run_dir = runs.resolve_run_dir(project, args.run_id)
    except runs.RunRefError as e:
        print(str(e), file=sys.stderr)
        return 1
    args.run_id = run_dir.name
    if args.cancel_graceful:
        return _cmd_cancel_graceful(run_dir, args.run_id)
    if args.graceful:
        return _cmd_request_graceful(run_dir, args.run_id)
    # Hard stop: lodge a `mode: "hard"` stop request, signal the engine (the POSIX
    # fast path), and let it tear the run down; kill its agent window either way.
    try:
        stopped = runs.stop_run(run_dir)
    except (runs.StopRunError, ProcessHostError) as e:
        print(str(e), file=sys.stderr)
        return 1
    workers_ok = _stop_live_workers(project, run_dir)
    if not stopped:
        print(f"run {args.run_id} already finished", file=sys.stderr)
        return 1
    print(f"run {args.run_id} stopped")
    return 0 if workers_ok else 1


def _stop_live_workers(project: Path, run_dir: Path) -> bool:
    """After a hard stop of a run, stop each worker run that may still run of
    the run itself (a parallel coordinator) and of every nested auto-sweep it
    composed (`runs.nested_sweep_runs`: each sweep run whose ``owner_run``
    names it and that does not run on its own under another live engine,
    re-read right before its workers are stopped), so
    a coordinator that died first cannot orphan live workers (a
    live coordinator stops them itself on its way down — a nested one off its
    owner's hard request; a second stop of a finished worker answers
    ``already-finished``). One line per worker. Which workers may still run is
    `coordinator_io.workers_that_may_run`'s judgement: a hard stop of a worker
    that may still run is the safe answer, and the stop of a record whose
    launch was interrupted before its pid was saved fences the run id against
    that launch (`coordinator_io.fence_worker_launch`). A stopped sweep or
    worker run is never scanned for nested sweeps (neither ever auto-sweeps),
    so its stop prints and exits as it did before nested sweeps coordinated; a
    run whose state cannot be read is scanned. No state is written
    here: the stopped run's engine stays the single writer of its own state,
    and a nested sweep's engine of its own; each resume reads a stopped worker
    dead and re-dispatches it. ``--graceful`` never comes here: the
    coordinator drains instead.

    Returns False when any worker could not be stopped or checked (each still
    attempted, the error on stderr), so ``stop`` exits 1 rather than report
    success over a worker that may still run. So does a run state that cannot
    be read — the stopped run's own, a nested sweep's, or any the nested-sweep
    scan could not read — and a runs dir that cannot be listed, each with an
    error on stderr: the run itself was stopped, but those worker records, and
    so whether a worker may still run, are unknown."""
    from .coordinator_io import ProcessWorkerSpawner, stop_worker_runs, workers_that_may_run

    def stop_workers_of(state: RunState) -> bool:
        if not state.workers:
            return True
        keys, check_faults = workers_that_may_run(project, state)
        ok = True
        for key, run_id, error in check_faults:
            ok = False
            print(f"worker run {run_id} ({key}): could not be checked: {error}", file=sys.stderr)
        for key, run_id, outcome, error in stop_worker_runs(
            project, state, spawner=ProcessWorkerSpawner(), keys=keys
        ):
            if error is not None:
                ok = False
                print(
                    f"worker run {run_id} ({key}): could not be stopped: {error}", file=sys.stderr
                )
            else:
                print(f"worker run {run_id} ({key}): {outcome}")
        return ok

    ok = True
    try:
        state = load_state(run_dir)
    except Exception as e:  # noqa: BLE001 — reported, and fails the stop's exit
        ok = False
        print(
            f"error: cannot read run state to stop its worker runs: {e}; if it is a "
            "parallel coordinator, its worker runs may still run: stop each with "
            "`bmad-loop stop <worker-run>`",
            file=sys.stderr,
        )
    else:
        ok = stop_workers_of(state) and ok
        if state.run_type == "sweep" or state.worker_of:
            # Neither a sweep nor a worker run ever auto-sweeps: no nested sweep
            # to walk, and an unrelated unreadable run must not change its exit.
            return ok
    nested, fault = runs.nested_sweep_runs(project, run_dir)
    if fault is not None:
        ok = False
        print(
            f"error: cannot read every run to find the nested sweeps of run {run_dir.name}: "
            f"{fault}; the worker runs of such a sweep may still run: stop each with "
            "`bmad-loop stop <worker-run>`",
            file=sys.stderr,
        )
    owner_pid = runs.read_pid(run_dir)
    for sweep_dir in nested:
        try:
            if runs.sweep_runs_on_its_own(sweep_dir, owner_pid):
                continue  # resumed standalone since the scan: its own engine stops its workers
            sweep_state = load_state(sweep_dir)
        except Exception as e:  # noqa: BLE001 — reported, and fails the stop's exit
            ok = False
            print(
                f"error: cannot read the state of nested sweep run {sweep_dir.name} to stop "
                f"its worker runs: {e}; its worker runs may still run: stop each with "
                "`bmad-loop stop <worker-run>`",
                file=sys.stderr,
            )
            continue
        ok = stop_workers_of(sweep_state) and ok
    return ok


def _cmd_cancel_graceful(run_dir: Path, run_id: str) -> int:
    """`stop --cancel-graceful`: discard a pending request so the run keeps going.

    Mode-neutral, like the clear it delegates to: the only hard request that can
    still be on disk for a human to reach is one `stop_run` deliberately left
    lodged after refusing to force-kill an unverifiable pid, and withdrawing that
    is a legitimate thing to want. So the messages name a *stop request*, not a
    graceful one (#319)."""
    if runs.clear_graceful_stop(run_dir):
        print(f"run {run_id}: stop request cancelled")
        return 0
    if runs.graceful_stop_requested(run_dir):
        # The clear answers False for "nothing pending" and "could not remove it"
        # alike; re-read so we never tell an operator their request is gone while it
        # is still on disk and still honorable. Exit 1 either way — only the message
        # differs, so no caller's exit-code expectation moves.
        print(
            f"run {run_id}: stop request could not be cancelled "
            f"({runs.STOP_REQUEST_FILE} is not removable) — it is still pending",
            file=sys.stderr,
        )
        return 1
    print(f"run {run_id} has no stop request pending", file=sys.stderr)
    return 1


def _cmd_request_graceful(run_dir: Path, run_id: str) -> int:
    """`stop --graceful`: ask a live run to finish its in-flight item, then stop
    cleanly (resumable). Delivery + refusal live in runs.request_graceful_stop;
    here we only translate its status token into operator-facing messaging."""
    try:
        outcome = runs.request_graceful_stop(run_dir)
    except runs.GracefulStopError as e:
        print(str(e), file=sys.stderr)
        return 1
    except OSError as e:
        # The lodge creates the file first and writes the body into it, and it
        # deliberately does not roll back a failed write (see _create_stop_request:
        # an unlink there resolves the *name*, so it could delete a hard request a
        # concurrent `stop` escalated onto it). So a write that failed part-way
        # still leaves a request standing, and a short body reads as graceful —
        # the mode we were asked for. Say so rather than reporting a clean failure
        # the operator would act on by asking again (#319).
        print(
            f"run {run_id}: stop request could not be written ({e}) — a graceful "
            f"request may still be pending; check `bmad-loop status {run_id}` and "
            f"use `bmad-loop stop {run_id} --cancel-graceful` to withdraw it",
            file=sys.stderr,
        )
        return 1
    if outcome == "already-pending":
        # Mode-neutral for the same reason `--cancel-graceful` is: the pending
        # request may be a *hard* one (a `stop` that could not prove the engine
        # dead leaves it lodged at rest), and the token is deliberately mode-blind.
        # Naming it "graceful" would report a strictly stronger stop as a weaker
        # one (#319).
        print(f"run {run_id} already has a stop request pending")
        return 0
    if outcome == "requested-unverifiable":
        print(
            f"run {run_id}: could not confirm a live engine (unverifiable pid) — the "
            f"request stands and fires if one is running",
            file=sys.stderr,
        )
    state = load_state(run_dir)
    if state.is_coordinator():
        # A parallel coordinator admits nothing new and lets its running worker
        # runs finish and land; the first non-terminal task may be a unit it never
        # admitted, so name the worker runs instead (DW-690).
        in_flight = ", ".join(state.in_flight_keys()) or "none"
        print(
            f"graceful stop requested — run {run_id} will stop after its in-flight work "
            f"finishes (in flight: {in_flight}); continue later with "
            f"`bmad-loop resume {run_id}`"
        )
        return 0
    # The in-flight item the run will finish before stopping: the first task not yet
    # in a terminal phase. None when the request lands between items (it takes effect
    # at the next boundary regardless).
    current = next((key for key, task in state.tasks.items() if not task.terminal), None)
    item = current if current is not None else "none in flight"
    print(
        f"graceful stop requested — run {run_id} will stop after the current item "
        f"completes (current item: {item}); continue later with `bmad-loop resume {run_id}`"
    )
    return 0


def _stop_or_block_live_engine(run_dir: Path, run_id: str, force: bool) -> int | None:
    """Shared delete/archive guard. One liveness sample drives both the warning and the
    block, so a mid-check identity flip can't fire one without the other. An unverifiable
    pid (``unknown``) warns but never blocks cleanup; only a provably-live engine blocks,
    or is stopped first under ``force``. Returns an exit code to propagate, or None to
    proceed with cleanup."""
    live = runs.engine_liveness(run_dir)
    if live == "unknown":
        print(f"run {run_id}: engine may still be live (unverifiable pid)", file=sys.stderr)
    if live == "alive":
        if not force:
            print(f"run {run_id} is still live — stop it first (or pass --force)", file=sys.stderr)
            return 1
        try:
            runs.stop_run(run_dir)
        except (runs.StopRunError, ProcessHostError) as e:
            print(str(e), file=sys.stderr)
            return 1
    return None


def cmd_delete(args: argparse.Namespace) -> int:
    project = _project(args)
    try:
        run_dir = runs.resolve_run_dir(project, args.run_id)
    except runs.RunRefError as e:
        print(str(e), file=sys.stderr)
        return 1
    args.run_id = run_dir.name
    if args.force:
        try:
            # Before `--force` can hard-stop a live engine: a held run is refused
            # anyway, and stopping it first would leave it stopped with nothing
            # deleted. Without `--force` a live run gets the live-engine refusal
            # first. `delete_run` re-checks under the lock.
            runs.refuse_held_sweep_closes(project, run_dir)
            runs.refuse_worker_held(run_dir)
        except (runs.HeldSweepClosesError, runs.RunHeldError) as e:
            print(str(e), file=sys.stderr)
            return 1
    rc = _stop_or_block_live_engine(run_dir, args.run_id, args.force)
    if rc is not None:
        return rc
    try:
        runs.delete_run(project, run_dir, force=args.force)
    except (runs.LiveEngineError, runs.HeldSweepClosesError, runs.RunHeldError) as e:
        # `--force` waives none: the held refusals name their own remedies.
        print(str(e), file=sys.stderr)
        return 1
    except runs.LiveSessionError as e:
        print(f"{e} (or pass --force)", file=sys.stderr)
        return 1
    print(f"run {args.run_id} deleted")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    project = _project(args)
    try:
        run_dir = runs.resolve_run_dir(project, args.run_id)
    except runs.RunRefError as e:
        print(str(e), file=sys.stderr)
        return 1
    args.run_id = run_dir.name
    if args.force:
        try:
            # As on `delete`: refuse a held run before `--force` can stop it.
            runs.refuse_held_sweep_closes(project, run_dir, "archive")
            runs.refuse_worker_held(run_dir, "archive")
        except (runs.HeldSweepClosesError, runs.RunHeldError) as e:
            print(str(e), file=sys.stderr)
            return 1
    rc = _stop_or_block_live_engine(run_dir, args.run_id, args.force)
    if rc is not None:
        return rc
    try:
        dest = runs.archive_run(project, run_dir, force=args.force)
    except (runs.LiveEngineError, runs.HeldSweepClosesError, runs.RunHeldError) as e:
        # `--force` waives none, as on `delete`.
        print(str(e), file=sys.stderr)
        return 1
    except runs.LiveSessionError as e:
        print(f"{e} (or pass --force)", file=sys.stderr)
        return 1
    print(f"run {args.run_id} archived to {dest}")
    return 0


def _is_psmux(mux: object) -> bool:
    """Whether ``mux`` is the bundled psmux backend, the one transport whose
    commands :func:`_psmux_command` can spell. ponytail: no generic renderer;
    an out-of-tree registry-namespaced backend gets its sessions named, not a
    command, until one needs more."""
    from .adapters.psmux_backend import PsmuxMultiplexer

    return isinstance(mux, PsmuxMultiplexer)


def _psmux_command(registry: str | None, verb: str) -> str:
    """A paste-ready PowerShell line running ``psmux <verb>`` against
    ``registry`` (psmux's own default when ``None``). Quoted the way
    ``_mux_info`` quotes its export line. psmux only (:func:`_is_psmux`)."""
    run = f"psmux {verb}"
    if registry is None:
        return run
    quoted = registry.replace("'", "''")
    return f"$env:{runs.PSMUX_DATA_DIR} = '{quoted}'; {run}"


def _superseded_ctl_kill_commands(
    project: Path, superseded: list[str], on_fault: Callable[[str], None]
) -> tuple[dict[str, str | None], list[str], list[str]]:
    """``({name: command that ends it}, ambiguous, withheld)`` for each control session
    in the registry in force under the name an earlier release minted for this
    project there (#733, ``runs.superseded_ctl_name``), picked out of
    ``superseded`` (``runs.legacy_registry_leftovers``' own-registry answer)
    rather than listed a second time.

    A command here and none for the legacy leftovers, because this session is
    ours beyond doubt — its name is a digest of this project's derived root —
    and nothing else will ever end it: no bmad-loop command addresses it. The
    caveat travels with the command: ending it kills whatever its windows
    still run. ``None`` for the command when the backend is not psmux
    (:func:`_is_psmux`): the session is named, and no command is advertised
    that could not run there.

    ``ambiguous`` holds each such name a run may own
    (``runs.superseded_ctl_may_be_run``, #915): it gets no command at all, so
    it is left out of the dict (and of ``--json`` ``legacy_kill_commands``)
    while ``superseded_ctl_sessions`` still names it. A check that could not
    be made goes to ``on_fault``, labelled with the registry (``cleanup`` keeps
    it apart from ``legacy_unverified``: the registry itself was listed).

    ``withheld`` holds each name withheld for a fault rather than a possible
    owner: every session when the name can no longer be derived, and a listed
    name that no longer matches it (each said through ``on_fault``). It gets no
    command either, but no run-ownership claim: nothing suggests a run owns it."""
    if not superseded:
        return {}, [], []
    from .adapters.multiplexer import MultiplexerError, get_multiplexer

    try:
        mux = get_multiplexer()
        root = mux.registry_root()
        old = mux.session_name_key(runs.superseded_ctl_name(project, root))
    except (MultiplexerError, runs.StateRootError, OSError, RuntimeError) as exc:
        # The listing derived it moments ago, so this is a fault, not "no such
        # session": withhold every command, and keep each name in `withheld`
        # so the text mode still names it.
        on_fault(f"could not derive the pre-upgrade control-session name: {exc}")
        return {}, [], list(superseded)
    # The exact name `runs.superseded_ctl_sessions` matched, never the shape: a
    # run's agent session `bmad-loop-ctl-<16 hex>` is spelled the same way.
    psmux = _is_psmux(mux)
    commands: dict[str, str | None] = {}
    ambiguous: list[str] = []
    withheld: list[str] = []
    label = root or runs.DEFAULT_REGISTRY_LABEL
    for name in superseded:
        if mux.session_name_key(name) != old:
            # Listed under a name that no longer derives (the root moved in
            # between): no command, but still named.
            on_fault(f"{label}: {name} no longer matches the pre-upgrade control-session name")
            withheld.append(name)
        elif runs.superseded_ctl_may_be_run(
            project, name, mux, on_fault=lambda msg: on_fault(f"{label}: {msg}")
        ):
            ambiguous.append(name)
        else:
            commands[name] = _psmux_command(root, f"kill-session -t '={name}'") if psmux else None
    return commands, ambiguous, withheld


#: Why a pre-upgrade control-session name gets no command (#915), said the
#: same way by cleanup and attach.
_MAY_BE_RUN = "a run with that id may own it"


def _warn_superseded_ctl(
    kill_commands: dict[str, str | None],
    ambiguous: list[str],
    withheld: list[str],
    faults: list[str],
) -> None:
    for fault in faults:
        print(f"note: {fault}", file=sys.stderr)
    for name in ambiguous:
        print(
            f"pre-upgrade control session {name} is still running in this project's "
            f"registry; {_MAY_BE_RUN} and no command is printed for it",
            file=sys.stderr,
        )
    for name in withheld:
        # A fault, not a possible owner (the note above says which): no
        # ownership claim, and no command until a cleanup can confirm the name.
        print(
            f"pre-upgrade control session {name} is still running in this project's "
            "registry; its name could not be confirmed (see the note above) and no "
            "command is printed for it",
            file=sys.stderr,
        )
    for name, command in kill_commands.items():
        how = f"end it with: {command}" if command else "end it with your multiplexer"
        print(
            f"pre-upgrade control session {name} is still running in this project's "
            "registry, and no bmad-loop command addresses it; once its runs have "
            "finished and every window in it shows the exit banner (ending it kills "
            f"what they still run), {how}",
            file=sys.stderr,
        )


def _warn_legacy_leftovers(
    project: Path,
    leftovers: dict[str, list[str]],
    unverified: list[str] | tuple[str, ...] = (),
) -> None:
    """Name what each legacy multiplexer registry still holds after the sweep.

    Silent on the normal path — the list is empty on every platform without a
    registry namespace and on every machine that never ran the pre-registry
    build. When it is not empty, saying nothing would be the failure: cleanup
    prints a removal count, and a count that quietly excludes sessions it chose
    not to migrate reads as "everything is clean". stderr rather than stdout, the
    `unverifiable_pid` precedent, so `cleanup > log` keeps the receipt; in
    `--json` mode this lives in the document instead and stderr stays empty.

    **One line per registry, naming it.** There is more than one legacy registry
    now — psmux's default, and any root this process displaced — and the
    operator's next action is to open the one holding these sessions. A message
    that named the default for all of them sent the reader to a registry the
    sessions are not in, and at documentation about a registry that is not
    theirs. `runs.legacy_registry_leftovers` maps names to registries so this
    does not have to guess, and omits a registry that holds nothing so no line
    here points somewhere empty.

    Points at the docs rather than printing a command. One of the things named
    here is the machine-wide control session, and `psmux kill-session` on it kills
    every child process in every one of its windows — including, on this
    backend, a window still running an engine (the parked wrapper runs the
    command first and parks only after it exits). A remedy this prints has to be
    safe to run at the moment it is printed; that one is not, so the care lives
    where there is room to state it.

    Deliberately unconditional on dry-run: a preview that omits the remainder
    would disagree with the run it is previewing.

    ``unverified`` names each legacy registry that could not be asked at all
    (DW-469): without a line for it, a registry that raised printed exactly what
    a registry holding nothing prints — nothing.

    A registry shaped like a root bmad-loop derived from another project path
    (`runs.foreign_registry_root`, #906) gets its own line: its control session
    and untagged sessions are not a migration remainder but most likely that
    project's, which is the one thing to say before anyone removes them. A
    session tagged as ours there is still named, and is still ours."""
    for line in unverified:
        print(
            f"legacy registry not checked for sessions left behind (not migrated): {line}",
            file=sys.stderr,
        )
    for registry, names in leftovers.items():
        if runs.foreign_registry_root(registry, project):
            print(
                f"left in {registry} ({runs.FOREIGN_REGISTRY}): "
                + ", ".join(names)
                + f" — {runs.FOREIGN_REGISTRY_HINT}",
                file=sys.stderr,
            )
            continue
        print(
            f"left in {registry} (not migrated): "
            + ", ".join(names)
            + " — still running, ownership unprovable there, or the shared control "
            "session; see docs/multiplexer-backends.md before removing any of them",
            file=sys.stderr,
        )


def cmd_cleanup(args: argparse.Namespace) -> int:
    from .adapters.multiplexer import MultiplexerError
    from .tui import launch  # pure stdlib; no textual import

    project = _project(args)
    # one partition sample drives the prune and every message below, so the
    # warnings and live count always match what was actually killed/skipped
    killed, live, unknown = runs.prune_sessions(project, dry_run=args.dry_run)
    # Read AFTER the prune, and by presence: what is still standing in the legacy
    # registry now that the sweep has run. On a dry run nothing was killed, so the
    # ids just announced as would-kills are handed over to be excluded — the plan
    # this command printed, never a second sample of it. Never raises: a registry
    # that could not be asked lands in `unverified` (DW-469), never in an empty
    # `leftovers` that reads as "nothing left".
    # Not `unverified`, which means a legacy registry could not be asked: these
    # are checks on this project's own registry for a pre-upgrade control
    # session (#915), its scan or a check that withheld its command.
    ctl_command_faults: list[str] = []
    leftovers, unverified, superseded_ctl = runs.legacy_registry_leftovers(
        project,
        announced=killed if args.dry_run else (),
        on_primary_fault=ctl_command_faults.append,
    )
    kill_commands, ambiguous_ctl, withheld_ctl = _superseded_ctl_kill_commands(
        project, superseded_ctl, ctl_command_faults.append
    )
    # The listing behind prune_sessions reads an unavailable backend as no
    # sessions; this names the cases where that is not a clean answer (#864).
    # A misconfigured process host fails the liveness read behind it: a scan
    # that could not run, carried like one rather than exiting 1 with stdout
    # empty and the sessions receipt lost (the ctl-window arm below, same).
    try:
        sessions_scan_error = runs.session_scan_error(project)
    except ProcessHostError as e:
        sessions_scan_error = str(e)
    if not args.json:
        if sessions_scan_error is not None:
            print(f"session prune failed: {sessions_scan_error}", file=sys.stderr)
        for run_id in sorted(unknown):
            # warn-only: unknown never blocks cleanup (same wording as delete/archive).
            # Pruning kills the tmux session, never the engine pid, so the warning
            # holds after the fact too. In JSON mode this lives in the document
            # instead (sessions.unverifiable_pid), leaving stderr empty.
            print(f"run {run_id}: engine may still be live (unverifiable pid)", file=sys.stderr)
    # The ctl-window half is raiser-side (its candidate scan probes has_session),
    # and the sessions above are ALREADY killed by the time it runs. Letting the
    # raise reach main()'s backstop prints an error and returns 1 with stdout
    # empty — which in --json mode destroys the record of those kills, leaving a
    # consumer unable to tell "killed nothing" from "killed three, lost the
    # receipt". The repair succeeded; only the observation failed, and
    # observation degrades. Mirrors what the TUI worker already does.
    #
    # dry-run kills nothing, so there is no kill outcome to partition: the
    # candidate list IS the plan, and the other two arms stay empty.
    scan_error: str | None = None
    try:
        if args.dry_run:
            windows, undetermined = launch.prunable_ctl_windows(project)
            survived, unverifiable = [], []
        else:
            windows, survived, unverifiable, undetermined = launch.prune_ctl_windows(project)
    except (MultiplexerError, UnicodeError, ProcessHostError) as e:
        # Three empty lists is the honest answer: the raise comes from the
        # candidate scan, so no window was killed or even chosen. But an empty
        # partition alone is also what a clean scan that found nothing emits, so
        # the document carries the failure as ctl_windows.scan_error — without
        # it a --json consumer accepts a failed preflight as "nothing to do".
        # UnicodeError: the scan's raiser-side probes decode with the strict
        # POSIX handler and do not all normalize a decode fault to the seam type
        # (#380); it is the same scan failure, and letting it reach main()'s
        # backstop would empty stdout of the sessions receipt this arm protects.
        # ProcessHostError: the evidence gate reads engine liveness (#864).
        print(f"ctl window prune failed: {e}", file=sys.stderr)
        windows, survived, unverifiable, undetermined = [], [], [], []
        scan_error = str(e)
    # Kept open, not planned or killed: whether their command still runs could
    # not be read (#876). In JSON mode the document carries them instead.
    if not args.json:
        for name, reason in undetermined:
            print(
                f"ctl window {name} left open: cannot tell whether its command still "
                f"runs ({reason})",
                file=sys.stderr,
            )
    if args.json:
        machine.emit(
            cleanup_document(
                dry_run=args.dry_run,
                killed=killed,
                live=live,
                unknown=unknown,
                windows=windows,
                windows_survived=survived,
                windows_unverifiable=unverifiable,
                scan_error=scan_error,
                windows_undetermined=[name for name, _reason in undetermined],
                # Flattened: `sessions.legacy_leftovers` is a documented
                # list of names and widening it would bump the schema. The
                # grouping serves the text mode, which has room to say where.
                legacy_leftovers=sorted({n for names in leftovers.values() for n in names}),
                legacy_unverified=unverified,
                legacy_kill_commands=kill_commands,
                sessions_scan_error=sessions_scan_error,
                superseded_ctl_sessions=superseded_ctl,
                superseded_ctl_unverified=ctl_command_faults,
            )
        )
        return 0
    if args.dry_run:
        if not killed and not windows:
            print("nothing to clean up")
        else:
            for run_id in killed:
                print(f"would kill session bmad-loop-{run_id}")
            for name in windows:
                print(f"would close ctl window {name}")
        if live:
            print(f"leaving {len(live)} live session(s) untouched")
        _warn_legacy_leftovers(project, leftovers, unverified)
        _warn_superseded_ctl(kill_commands, ambiguous_ctl, withheld_ctl, ctl_command_faults)
        return 0
    # The count now excludes non-removals, so on stdout alone a smaller number is
    # indistinguishable from a quieter sweep — and `cleanup > log` keeps only
    # stdout. The marker travels with the count; the names stay on stderr, the
    # unverifiable_pid precedent.
    unaccounted = len(survived) + len(unverifiable)
    print(
        f"removed {len(killed)} session(s), {len(windows)} ctl window(s)"
        + (f" ({unaccounted} not verified — see stderr)" if unaccounted else "")
    )
    # Only ever printed when a kill did not verifiably land — silence on the
    # normal path, and the count above now excludes these rather than counting
    # them as removed (#435). Both are retried by the next cleanup.
    if survived:
        # Same wording as the TUI toast: one claim, one phrase, so an operator
        # moving between the two surfaces is reading the same thing.
        print(f"ctl window(s) still open after the kill: {', '.join(survived)}", file=sys.stderr)
    _warn_legacy_leftovers(project, leftovers, unverified)
    _warn_superseded_ctl(kill_commands, ambiguous_ctl, withheld_ctl, ctl_command_faults)
    if unverifiable:
        # Not "killed but unverifiable": kill_window is a silent no-op on a
        # transport failure, so whether the kill even reached the server is part
        # of what is unknown here.
        print(
            f"ctl window(s) kill attempted, outcome unverifiable: {', '.join(unverifiable)}",
            file=sys.stderr,
        )
    if live:
        print(f"left {len(live)} live session(s) untouched")
    return 0


def _dir_size(path: Path) -> int:
    """Best-effort total bytes under ``path``, never crossing a redirect out of
    it — see :func:`walk_files_unlinked` for why plain ``os.walk`` is not enough.
    Sizes with ``lstat``, so a symlinked file counts as the link it is."""
    total = 0
    for f in walk_files_unlinked(path):
        try:
            total += f.lstat().st_size
        except OSError:
            pass
    return total


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def _held_closes_reason(e: runs.HeldSweepClosesError) -> str:
    """`clean`'s one-line skip reason for a run `delete_run` refuses because it
    holds unlanded sweep ledger closes, or could not be checked."""
    if e.reason is not None:
        return (
            f"could not be checked for sweep ledger closes whose code never landed "
            f"({e.reason}); repair it and retry, or `bmad-loop resume {e.run_id}` once it "
            "reads; a run confirmed to hold none can be removed by hand"
        )
    return (
        f"holds sweep ledger closes whose code never landed ({', '.join(e.dw_ids)}); "
        f"`bmad-loop resume {e.run_id}` lands or reopens them"
    )


def _worker_coordinator(run_dir: Path) -> str:
    """The coordinator run id a worker run names, for an operator message."""
    try:
        return load_state(run_dir).worker_of or "?"
    except Exception:  # noqa: BLE001 — display only
        return "?"


def cmd_clean(args: argparse.Namespace) -> int:
    """Reclaim disk from concluded runs: tear down worktrees leaked by a
    mid-flight stop, trim heavy scaffolding from runs kept for history, and
    archive/delete runs past the retention window. Only terminal (finished or
    stopped) runs are touched; running, unknown-host, paused and interrupted
    runs, and sweep runs holding unlanded ledger closes, are always left intact.
    So are a worker run its unfinished coordinator still integrates from and a
    run that lends a kept worktree to an unfinished replay run, each named on
    stderr.

    Every per-candidate refusal is DATA, never an abort: this is a sweep, so one
    busy run must not cost the operator the report of the runs already reclaimed
    around it (they only reach stdout in the post-loop emission). That is why the
    removals here take the run's state lock with ``wait_for_lock=False`` — a lock
    someone else holds already means what this command reports anyway, and
    waiting for it is unbounded on POSIX, where ``fcntl.flock`` never times
    out."""
    project = _project(args)
    paths = bmadconfig.load_paths(project)
    repo = paths.repo_root
    pol = policy_mod.load(_policy_path(project))
    keep = set(args.keep or ())
    retain = args.retain if args.retain is not None else pol.cleanup.run_retention
    dry = args.dry_run

    reclaimable: list[Path] = []
    protected: list[str] = []
    # A run the listing could not read is never a candidate, which only ever keeps
    # more: it is neither reclaimed nor counted toward the retention window. The
    # fault is still reported (DW-468) — "nothing to reclaim" over an unreadable
    # runs dir is not the answer.
    run_dirs, listing_fault = runs.list_run_dirs(project)
    if listing_fault is not None and not args.json:
        print(f"warning: run listing incomplete: {listing_fault}", file=sys.stderr)
    for run_dir in run_dirs:
        if run_dir.name in keep:
            protected.append(run_dir.name)
        elif runs.worker_held(run_dir):
            # A parallel worker run whose coordinator is unfinished: its BUILT
            # worktree is what the coordinator integrates from. Reported, like a
            # held sweep run, rather than silently kept.
            protected.append(run_dir.name)
            if not args.json:
                print(
                    f"run {run_dir.name}: held by coordinator run "
                    f"{_worker_coordinator(run_dir)} — left untouched",
                    file=sys.stderr,
                )
        elif runs.lease_held(run_dir):
            # A run that lends a kept worktree to an unfinished replay run: the
            # replay re-verifies in that tree. Reported the same way.
            protected.append(run_dir.name)
            if not args.json:
                print(
                    f"run {run_dir.name}: held by replay run "
                    f"{runs.lease_borrowers_text(run_dir)} — left untouched",
                    file=sys.stderr,
                )
        elif runs.reclaimable(run_dir):
            reclaimable.append(run_dir)
        else:
            protected.append(run_dir.name)

    past = {
        p.name
        for p in runs.runs_past_retention(
            reclaimable, keep_n=retain, keep_days=pol.cleanup.retention_days
        )
    }

    freed = 0
    worktrees: list[str] = []
    trimmed: list[str] = []
    archived: list[str] = []
    deleted: list[str] = []
    unverifiable: list[str] = []
    worktree_faults: list[str] = []
    for run_dir in reclaimable:
        if runs.live_session_may_be_ours(project, run_dir.name):
            # `reclaimable` is keyed on engine pid liveness, so an orphan — engine
            # dead, agent session still live — passes it, and everything below this
            # point mutates: the worktree the session may still be working in, the
            # trimmed artifacts, and the run dir itself, which for an untagged
            # session is the only ownership proof a later prune can read (#419).
            # So the guard is the first thing in the loop, ahead of every mutation,
            # and the run is reported untouched rather than half-reclaimed.
            # `cleanup` clears the session — but for an untagged one it proves
            # ownership by this same run dir, so the operator confirms first
            # (`bmad-loop attach <id>`); the next `clean` then reclaims the run.
            protected.append(run_dir.name)
            if not args.json:
                print(
                    f"run {run_dir.name}: agent session still live — left untouched",
                    file=sys.stderr,
                )
            continue
        # A sweep run that holds ledger closes whose code never landed (or cannot
        # be checked) is the only record that can land or reopen them, and its
        # unit worktree may be where that code still sits. So on every arm it is
        # left whole: asked once here, ahead of the worktree reconcile, the trim
        # and the removal, it is reported protected rather than half-reclaimed
        # (DW-572/DW-573). `delete_run` and `archive_run` still refuse it under
        # the lock, which the removal's handler below reports.
        try:
            runs.refuse_held_sweep_closes(project, run_dir)
        except runs.HeldSweepClosesError as e:
            protected.append(run_dir.name)
            if not args.json:
                outcome = "not removed" if run_dir.name in past else "left untouched"
                print(
                    f"run {run_dir.name}: {_held_closes_reason(e)} — {outcome}",
                    file=sys.stderr,
                )
            continue
        if runs.engine_liveness(run_dir) == "unknown":
            # warn-only: unknown never blocks cleanup, but say so before removal.
            # In JSON mode this lives in the document instead (unverifiable_pid),
            # leaving stderr empty.
            unverifiable.append(run_dir.name)
            if not args.json:
                print(
                    f"run {run_dir.name}: engine may still be live (unverifiable pid)",
                    file=sys.stderr,
                )
        # measure before mutating so the reclaim estimate holds for --dry-run too.
        # Sized over `heavy_run_entries`, not over "worktrees" alone: that is the
        # exact set `trim_run_dir` removes, so the estimate cannot go stale the
        # next time an entry joins it (the verifier stream store did).
        heavy_bytes = sum(_dir_size(p) for p in runs.heavy_run_entries(run_dir) if p.is_dir())
        run_bytes = _dir_size(run_dir)
        # collect, never print-as-you-mutate: the document is emitted once at the
        # end, so every per-item line has to survive the loop as data
        # The worktree reconcile and the trim (which takes `worktrees/` too) run
        # under the run's state lock, the holds re-read there: a replay mint
        # writes its mount lease under the lender's lock (`unitreplay._lease_mount`),
        # so a lease cannot land between the read and the removal. Released before
        # `delete_run`/`archive_run`, which take the same lock and re-check both.
        try:
            with contextlib.ExitStack() as held:
                try:
                    held.enter_context(state_lock(run_dir, blocking=False))
                except LockUnavailableError:
                    raise
                except OSError as e:
                    # The acquisition alone, never the body: the lock sidecar could
                    # not be provisioned. A per-run fault, so the runs already
                    # reclaimed stay reported and `--json` still emits its document.
                    protected.append(run_dir.name)
                    worktree_faults.append(
                        f"{run_dir.name}: cannot take the run's state lock "
                        f"({type(e).__name__}: {e}) — left untouched"
                    )
                    if not args.json:
                        print(
                            f"warning: run {run_dir.name}: cannot take the run's state "
                            f"lock ({type(e).__name__}: {e}) — left untouched",
                            file=sys.stderr,
                        )
                    continue
                if runs.worker_held(run_dir) or runs.lease_held(run_dir):
                    protected.append(run_dir.name)
                    if not args.json:
                        print(
                            f"run {run_dir.name}: became held by another run mid-clean "
                            "— left untouched",
                            file=sys.stderr,
                        )
                    continue
                run_worktrees, wt_fault = runs.reconcile_orphan_worktrees(
                    repo, run_dir, dry_run=dry
                )
                if run_dir.name in past:
                    shrunk = runs.trim_run_dir(run_dir, dry_run=dry)  # shrink before archiving
                elif pol.cleanup.trim_artifacts:
                    shrunk = runs.trim_run_dir(run_dir, dry_run=dry)
                else:
                    shrunk = False
        except LockUnavailableError:
            protected.append(run_dir.name)
            if not args.json:
                print(
                    f"run {run_dir.name}: run state locked by another process — left untouched",
                    file=sys.stderr,
                )
            continue
        if wt_fault is not None:
            # DW-470: not "no orphaned worktrees". The passes below still run —
            # their git admin entries may outlive a trim, which `git worktree
            # prune` clears once git answers again.
            worktree_faults.append(f"{run_dir.name}: {wt_fault}")
            if not args.json:
                print(
                    f"warning: run {run_dir.name}: worktree reconcile incomplete: {wt_fault}",
                    file=sys.stderr,
                )
        for wt in run_worktrees:
            worktrees.append(str(wt))
            if not args.json:
                print(f"{'would remove' if dry else 'removed'} worktree {wt}")
        if run_dir.name in past:
            freed += run_bytes
            try:
                if args.hard or not pol.cleanup.archive_old:
                    if not dry:
                        runs.delete_run(project, run_dir, wait_for_lock=False)
                    deleted.append(run_dir.name)
                else:
                    if not dry:
                        runs.archive_run(project, run_dir, wait_for_lock=False)
                    archived.append(run_dir.name)
            except (
                runs.LiveEngineError,
                runs.LiveSessionError,
                runs.HeldSweepClosesError,
                runs.RunHeldError,
                LockUnavailableError,
            ) as e:
                # A session or engine appeared between the loop-top sample and the
                # authoritative removal transaction — or the run's state lock is
                # held, which says the same thing one layer down and is the only
                # one of the three that reports it in this window: `resume` takes
                # the lock FIRST and publishes its pid LAST, so for its whole
                # preflight (git work bounded by `[limits] git_timeout_s`) the
                # pid/session guards above still read dead and only the lock
                # objects. Record this run instead of letting one racer abort the
                # whole invocation, then continue with its siblings. Correct the
                # estimate down to what actually went.
                #
                # `LockUnavailableError` and NOT a bare `except OSError`: that
                # would also catch `platform_util.UnconfinedWriteError`, an
                # OSError subclass raised when a write escapes its root, and file
                # a containment refusal as a benign "left untouched".
                freed += heavy_bytes - run_bytes
                # Classify by what happened, not by what was intended: the steps
                # above may already have taken this run's worktree and artifacts,
                # and `protected` means "left untouched" in the --json contract.
                # Only a run nothing reached is protected; one already shrunk is
                # trimmed, which is exactly the state it ends in.
                (trimmed if run_worktrees or shrunk else protected).append(run_dir.name)
                if not args.json:
                    if isinstance(e, runs.LiveSessionError):
                        reason = "agent session appeared mid-clean"
                    elif isinstance(e, runs.HeldSweepClosesError):
                        reason = _held_closes_reason(e)
                    elif isinstance(e, runs.WorkerHeldError):
                        reason = "worker run held by its unfinished coordinator"
                    elif isinstance(e, runs.LeaseHeldError):
                        reason = "run lends its kept worktree to an unfinished replay run"
                    elif isinstance(e, LockUnavailableError):
                        reason = "run state locked by another process"
                    else:
                        reason = "engine resumed mid-clean"
                    print(
                        f"run {run_dir.name}: {reason} — not removed",
                        file=sys.stderr,
                    )
        elif shrunk:
            freed += heavy_bytes
            trimmed.append(run_dir.name)

    # After the loop, so the counterparts the removals above already took are gone
    # from the enumeration rather than counted twice. Their bytes stay out of
    # `freed` on purpose: a state dir holds consumed event files and nothing else,
    # so sizing every one of them would buy kilobytes of accuracy for a walk of a
    # second tree. The count is the honest report of what went.
    swept_dirs, state_dir_fault = runs.reconcile_orphan_state_dirs(project, dry_run=dry)
    swept = len(swept_dirs)
    if state_dir_fault is not None and not args.json:
        # DW-470: a sweep that could not run is not "swept 0" — and not "nothing
        # to reclaim" either, which the summary below still prints on its own terms.
        print(f"warning: orphaned state-dir sweep incomplete: {state_dir_fault}", file=sys.stderr)

    if args.json:
        machine.emit(
            clean_document(
                dry_run=dry,
                retain=retain,
                cleanup_policy=pol.cleanup,
                freed_bytes=freed,
                worktrees=worktrees,
                trimmed=trimmed,
                archived=archived,
                deleted=deleted,
                protected=protected,
                unverifiable_pid=unverifiable,
                state_dirs_swept=swept,
                listing_fault=listing_fault,
                worktree_faults=worktree_faults,
                state_dir_fault=state_dir_fault,
            )
        )
        return 0
    reclaimed = bool(worktrees or trimmed or archived or deleted)
    if reclaimed:
        head = "would reclaim" if dry else "reclaimed"
        print(
            f"{head} ~{_human_bytes(freed)}: {len(worktrees)} worktree(s), "
            f"{len(trimmed)} run(s) trimmed, {len(archived)} archived, {len(deleted)} deleted"
        )
        for name in archived:
            print(f"  archived {name} -> .bmad-loop/archive/{name}.tar.gz")
        for name in deleted:
            print(f"  deleted {name}")
    if swept:
        # its own line rather than a fifth count in the summary above, which is a
        # reclaimed-bytes report these dirs are deliberately outside of
        print(f"{'would sweep' if dry else 'swept'} {swept} orphaned run state dir(s)")
    if not reclaimed and not swept:
        print("nothing to reclaim")
    if protected:
        print(f"left {len(protected)} live/resumable run(s) untouched")
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    project = _project(args)
    # Apply low-frame-rate mode *before* importing textual: it reads TEXTUAL_FPS
    # / TEXTUAL_ANIMATIONS once at import time. setdefault so an explicit value
    # in the user's environment still wins. policy.load is textual-free.
    if args.low_frame_rate or policy_mod.load(_policy_path(project)).tui.low_frame_rate:
        os.environ.setdefault("TEXTUAL_FPS", "15")
        os.environ.setdefault("TEXTUAL_ANIMATIONS", "none")
    try:
        from .tui.app import run_tui
    except ModuleNotFoundError as e:
        # Failure-gated, not allowlisted (#678): ANY missing third-party module on
        # the TUI import chain (rich and pyte import before textual; a future dep
        # would too) means the [tui] extra is absent. Only a missing bmad_loop.*
        # submodule — a packaging defect, not an install state the hint can fix —
        # re-raises.
        if (e.name or "").partition(".")[0] != "bmad_loop":
            print(
                "error: the TUI requires optional dependencies — uv tool install 'bmad-loop[tui]'",
                file=sys.stderr,
            )
            return 1
        raise
    return run_tui(project)


def cmd_probe(args: argparse.Namespace) -> int:
    from . import probe as probe_mod
    from . import sanitize
    from .adapters.profile import ProfileError, get_profile

    project = _project(args)
    # What this invocation actually produces — the operator messages below say
    # "report" only when a report was rendered; --json renders a document.
    noun = "document" if args.json else "report"
    hints = probe_mod.Hints(
        binary=args.binary,
        transcript=args.transcript,
        session_dir=args.session_dir,
        model=args.model,
    )

    profile = None
    codex_profile_error = False
    try:
        profile = get_profile(args.cli, project)
    except ProfileError as e:
        if args.cli == "codex":
            codex_profile_error = True
        if not args.binary:
            prefix = "Codex hook trust unverifiable: " if codex_profile_error else ""
            print(f"FAIL: {prefix}{e}", file=sys.stderr)
            return 1
        # Human-facing notice — stderr in JSON mode, where stdout is the document.
        # Withheld under --workspace: an unknown profile cannot answer it, and the
        # FAIL below would contradict an `ok:` printed first.
        if not codex_profile_error and args.workspace is None:
            print(
                f"  ok: unknown profile {args.cli!r}; reduced {noun} from --binary {args.binary}",
                file=sys.stderr if args.json else sys.stdout,
            )

    # --workspace asks a question only a declared [workspace_trust] table can
    # answer; an unknown profile (reduced --binary report) cannot either (DW-390).
    if args.workspace is not None and (profile is None or profile.workspace_trust is None):
        if profile is None:
            detail = f"no loadable profile for {args.cli!r}"
        else:
            detail = f"profile {profile.name!r} declares none"
        print(
            f"FAIL: --workspace needs a profile declaring [workspace_trust]; {detail}",
            file=sys.stderr,
        )
        return 1

    if profile is not None and profile.hookless:
        print(
            f"{profile.name}: hookless HTTP/SSE profile — probe-adapter finalizes "
            "tmux/transcript-driven CLIs (hook dialects, transcript shapes) and has "
            "nothing to collect here. The HTTP contract is documented in the "
            "opencode_http adapter (src/bmad_loop/adapters/opencode_http.py).",
            file=sys.stderr,
        )
        return 1

    # Pseudonymize the one identifier-shaped value the probe KNOWS is the
    # user's (diagnose aliases the same value, ns="project"): the project
    # directory name, which would otherwise pass the location redaction's
    # identifier gate verbatim. Registration is skipped when the name collides
    # with a token that legitimately appears in the report (the CLI or binary
    # name) — otherwise the guard's repair pass would rewrite every occurrence
    # of that legitimate token into the alias and mangle the report.
    pseudo = sanitize.Pseudonymizer()
    legit_tokens = {args.cli, Path(args.binary).name if args.binary else ""}
    if profile is not None:
        legit_tokens.add(Path(profile.binary).name)
    if project.name not in legit_tokens:
        pseudo.alias(project.name, ns="project")

    if args.probe:
        if profile is None:
            prefix = "Codex hook trust unverifiable: " if codex_profile_error else ""
            print(
                f"FAIL: {prefix}--probe needs a known profile (its hook dialect/events)",
                file=sys.stderr,
            )
            return 1
        finding = probe_mod.probe(
            cli=args.cli,
            profile=profile,
            project=project,
            hints=hints,
            timeout_s=args.timeout,
            keep_temp=args.keep_temp,
            pseudo=pseudo,
        )
    else:
        finding = probe_mod.scan(
            cli=args.cli, profile=profile, project=project, hints=hints, pseudo=pseudo
        )
    if args.workspace is not None and profile is not None:
        probe_mod.check_workspace_trust(finding, profile, Path(args.workspace))
    if codex_profile_error:
        finding.hook_trust = "unverifiable"
        finding.warnings.append("Codex hook trust unverifiable: profile cannot be loaded")
        finding.next_steps.append("Repair the Codex profile, then re-run the probe")

    # One or the other, never both: --json selects the pure JSON document
    # (machine.py contract), otherwise the human-readable markdown report.
    # Either way the renderer runs the egress self-check over its own rendered
    # bytes and raises instead of returning tainted output.
    repairs: list[tuple[str, int]] = []
    try:
        if args.json:
            report = probe_mod.render_json(finding, pseudo=pseudo, repairs=repairs)
        else:
            report = probe_mod.render_markdown(finding, pseudo=pseudo, repairs=repairs)
    except probe_mod.LeakDetected as e:
        # Fail closed BEFORE any egress: message → stderr, stdout stays empty,
        # no partial --out file, exit != 0 (the machine.py error shape).
        print(
            f"FAIL: refusing to emit — leak self-check fired: {', '.join(e.rules)}",
            file=sys.stderr,
        )
        print(
            "hint: sensitive[project:<alias>] is your project directory name; any "
            "other rule means PII/secret-shaped content reached the report — please "
            "report the rule names above as a bmad-loop bug",
            file=sys.stderr,
        )
        return 1

    if repairs:
        merged: dict[str, int] = {}
        for label, count in repairs:
            merged[label] = merged.get(label, 0) + count
        summary = ", ".join(f"{label} x{count}" for label, count in sorted(merged.items()))
        print(
            f"warning: leak backstop pseudonymized {sum(merged.values())} stray "
            f"occurrence(s) ({summary}) — a per-field routing gap in bmad-loop; "
            "please include this line in your bug report",
            file=sys.stderr,
        )

    # Every `ok:` trailer is human-facing chatter, so in JSON mode it goes to
    # stderr — stdout is the document alone, or empty when --out took it.
    trailers = sys.stderr if args.json else sys.stdout
    trust_ok = finding.hook_trust in (None, "trusted") and finding.workspace_trust in (
        None,
        "trusted",
    )
    trailer_prefix = "ok" if trust_ok else "FAIL"
    if args.out:
        out_path = Path(args.out)
        if args.json:
            machine.write_document(out_path, report)
        else:
            out_path.write_text(report, encoding="utf-8")
        print(
            f"  {trailer_prefix}: {noun} written to {out_path} ({len(finding.warnings)} warning(s))",
            file=trailers,
        )
    else:
        if args.json:
            machine.emit_document(report)
        else:
            print(report)
        print(
            f"  {trailer_prefix}: {finding.mode} {noun} for {args.cli} "
            f"({len(finding.warnings)} warning(s))",
            file=trailers,
        )
    return 0 if trust_ok else 1


def cmd_diagnose(args: argparse.Namespace) -> int:
    from . import diagnostics, sanitize

    project = _project(args)
    if args.all:
        run_dirs, fault = runs.list_run_dirs(project)
        if fault is not None:
            print(f"warning: run listing incomplete: {fault}", file=sys.stderr)
    elif args.run_id:
        try:
            run_dirs = [runs.resolve_run_dir(project, args.run_id)]
        except runs.RunRefError as e:
            print(str(e), file=sys.stderr)
            return 1
    else:
        latest = _latest_run_dir(project)
        run_dirs = [latest] if latest is not None else []
    if not run_dirs:
        print("no runs found", file=sys.stderr)
        return 1

    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect(
        run_dirs, pseudo=pseudo, cap=args.max_journal_entries, project=project
    )
    repairs: list[tuple[str, int]] = []
    fail_rules: list[str] | None = None
    report = ""
    try:
        # Exactly one render — JSON mode skips render_markdown entirely. The
        # warrant has two halves, and only the first is about coverage:
        #   FIELDS: render_json's asdict() covers every field the markdown report
        #     merely samples, so nothing escapes the guard by not being rendered.
        #   ENCODING: json.dumps is NOT a faithful carrier of the bytes the guard
        #     matches on — it doubles backslashes and (by default) escapes
        #     non-ASCII, which silently defeated the absolute-home-path and
        #     sensitive-value rules that the markdown pass used to catch. That is
        #     closed at the source, not here: sanitize._ABS_HOME_RE now matches the
        #     escaped separator too, and render_json dumps with ensure_ascii=False.
        # So the JSON self-check is a superset in field coverage and equal in
        # encoding fidelity — never rely on the field half alone.
        # Dropping the second render also fixes a live double-count: both renders
        # extend the same `repairs` list, inflating the warning ~2x.
        if args.json:
            report = diagnostics.render_json(diag, pseudo=pseudo, repairs=repairs)
        else:
            report = diagnostics.render_markdown(diag, pseudo=pseudo, repairs=repairs)
    except diagnostics.LeakDetected as e:
        fail_rules = e.rules

    if args.legend:
        # Written even when the self-check refused: the legend is what decodes a
        # sensitive[<ns>:<alias>] rule name, and it never leaves this machine.
        legend_path = Path(args.legend)
        # The legend reverses the pseudonyms, so it must never land world-readable
        # via the inherited umask — create it owner-only (0600).
        fd = os.open(legend_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(pseudo.legend(), f, indent=2)
            f.write("\n")
        print(
            f"  ok: alias legend written to {legend_path} — LOCAL ONLY, do NOT share "
            "(it reverses the pseudonyms); delete after use",
            file=sys.stderr,
        )

    if fail_rules is not None:
        # The output tripped the final self-check — fail closed, emit no dump.
        print(
            f"FAIL: refusing to emit — leak self-check fired: {', '.join(fail_rules)}",
            file=sys.stderr,
        )
        print(
            "hint: sensitive[<ns>:<alias>] names a pseudonymized identifier; rerun with "
            "--legend FILE to decode it locally (never share the legend), and report the "
            "rule names above as a bmad-loop bug",
            file=sys.stderr,
        )
        return 1

    if repairs:
        merged: dict[str, int] = {}
        for label, count in repairs:
            merged[label] = merged.get(label, 0) + count
        summary = ", ".join(f"{label} x{count}" for label, count in sorted(merged.items()))
        print(
            f"warning: leak backstop pseudonymized {sum(merged.values())} stray "
            f"occurrence(s) ({summary}) — a per-field routing gap in bmad-loop; "
            "please include this line in your bug report",
            file=sys.stderr,
        )

    if args.out:
        out_path = Path(args.out)
        if args.json:
            # Verbatim, validated, newline-terminated — byte-identical to the
            # stdout form, and the same bytes render_json's self-check verified.
            machine.write_document(out_path, report)
        else:
            out_path.write_text(report, encoding="utf-8")
        print(
            f"  ok: sanitized diagnostics for {len(diag.runs)} run(s) written to {out_path}",
            # JSON mode must leave stdout empty even when the document went to a
            # file; text mode keeps the trailer on stdout, as before.
            file=sys.stderr if args.json else sys.stdout,
        )
    elif args.json:
        # Verbatim: these are the exact bytes render_json's self-check verified.
        machine.emit_document(report)
    else:
        print(report)
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    from .install import install_into

    project = _project(args)
    if args.cli:
        clis = tuple(args.cli)
    else:
        # missing policy file yields defaults -> ("claude",)
        pol = policy_mod.load(_policy_path(project))
        clis = tuple(dict.fromkeys(pol.adapter.resolved(role).name for role in ROLES))
    workspace = policy_mod.load(_policy_path(project)).workspace
    if workspace.enabled:
        try:
            docs, _ = multirepo.roots(project, workspace)
        except (verify.GitError, OSError) as e:
            print(f"error: {_policy_path(project)}: {e}", file=sys.stderr)
            return 1
        print(f"workspace: {project}; installing hooks and skills in its BMAD repository {docs}")
        return install_into(
            docs, clis=clis, skills=args.skills, force_skills=args.force_skills, config_root=project
        )
    return install_into(project, clis=clis, skills=args.skills, force_skills=args.force_skills)


def cmd_relay(args: argparse.Namespace) -> int:
    """``bmad-loop relay <Event>`` — the hook relay as an installed console script.

    ``init`` registers the absolute entry point belonging to this installation.
    ``hooks.relay-present`` checks the path each registration actually names.

    Total by contract, unlike every other handler: a coding CLI runs this INSIDE
    the session whose completion it reports, and several of them surface a
    non-zero hook exit as a failed tool call in that session. So nothing here
    escalates. :func:`events.relay` already swallows the relay-level failures
    (unset env, garbage stdin, a hostile events dir); the backstop below covers
    the rest — an unexpected exception is a bug in this file, and a bug must not
    be the reason a run's Stop signal turns into a broken session. It reports on
    stderr, never stdout: hook stdout is parsed by the host.

    Dispatched from ``main()`` BEFORE its shared ``try``/``except`` on purpose —
    see the comment there.
    """
    try:
        return events.relay(args.event, sys.stdin)
    except Exception as e:
        # Deliberately broad, and deliberately not re-raised: the alternative to a
        # diagnostic line here is a traceback on the host's hook channel plus a
        # non-zero rc. Narrower than the BaseException it could be — a Ctrl+C or a
        # SystemExit is not a relay-level problem and keeps its own exit path.
        print(f"bmad-loop relay: {type(e).__name__}: {e}", file=sys.stderr)
        return ExitCode.OK


_python_formatwarning = warnings.formatwarning


def _format_warning(
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    line: str | None = None,
) -> str:
    """A ``PolicyDeprecationWarning`` reaches a CLI user as one
    ``bmad-loop: warning: <message>`` line, not Python's ``path:lineno`` plus
    source-line form, which points into site-packages. Every other category keeps
    the stdlib format (#835)."""
    if issubclass(category, policy_mod.PolicyDeprecationWarning):
        return f"bmad-loop: warning: {message}\n"
    return _python_formatwarning(message, category, filename, lineno, line)


def main(argv: list[str] | None = None) -> int:
    warnings.formatwarning = _format_warning
    parser = argparse.ArgumentParser(
        prog="bmad-loop",
        description="Deterministic orchestrator for the BMAD implementation phase",
    )
    parser.add_argument("--version", action="version", version=f"bmad-loop {__version__}")
    # Hidden: composed by the TUI launcher (`tui/launch.py` `start_detached`) for a
    # detached child, never typed by hand. See the handling after `parse_args`.
    parser.add_argument("--displaced-registry-root", help=argparse.SUPPRESS)
    # Hidden, composed the same way: the launcher's own state root and registry
    # root, handed to a parked engine in its argv because inheritance cannot
    # deliver them (a stale multiplexer server, #731; `PSMUX_BARE_ENV`, #730).
    parser.add_argument("--state-root", help=argparse.SUPPRESS)
    parser.add_argument("--registry-root", help=argparse.SUPPRESS)
    # Hidden, composed the same way: this process runs in a window the launcher
    # minted (`_ctl_minted`, `_drive_ctl_launch`, `tui.launch.claim_ctl_window`,
    # #925).
    parser.add_argument("--ctl-launch", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help: str, *, aliases=()) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help, aliases=aliases)
        p.add_argument("--project", default=".", help="target project root (default: cwd)")
        p.set_defaults(func=func)
        return p

    init_p = add(
        "init", cmd_init, "install hooks + skills + policy template into the target project"
    )
    init_p.add_argument(
        "--cli",
        action="append",
        metavar="PROFILE",
        help="CLI profile(s) to register hooks for (claude | codex | gemini | copilot | "
        "antigravity | opencode-http (alias: opencode) | custom; "
        "repeatable; default: profiles referenced by .bmad-loop/policy.toml, or claude)",
    )
    init_p.add_argument(
        "--no-skills",
        dest="skills",
        action="store_false",
        help="skip installing the bundled bmad-loop-* skills (hooks/policy only)",
    )
    init_p.add_argument(
        "--force-skills",
        action="store_true",
        help="overwrite bmad-loop-* skill dirs that already exist (default: skip them)",
    )
    validate_p = add("validate", cmd_validate, "preflight checks; exit non-zero on failure")
    validate_p.add_argument(
        "--spec",
        metavar="FOLDER",
        help="validate stories mode against this epic spec folder's stories.yaml "
        "(overrides [stories].source; skips the sprint-status gate)",
    )
    validate_p.add_argument(
        "--render-probe",
        action="store_true",
        help="also execute each dev skill's render command (from its SKILL.md) in a "
        "throwaway temp copy of _bmad/ + the skill (no coding CLI, project untouched; "
        "the launcher, typically `uv run --no-cache`, fetches the renderer's deps on "
        "each probe, so it needs network access)",
    )
    validate_p.add_argument(
        "--probes",
        action="store_true",
        help="also execute every [environment] probe from .bmad-loop/policy.toml on this "
        "host (all of them, not fail-fast; each bounded by probe_timeout_s); a probe "
        "that fails, times out or cannot be started fails validate. Also launch each "
        "role's coding CLI once, with no prompt, and fail on a startup dialog its first "
        "screen shows. In tickets mode, also probe the project's tickets.py for the "
        "commands bmad-loop needs",
    )
    machine.add_json_flag(validate_p, "check findings")

    mux_p = add(
        "mux",
        cmd_mux,
        "list terminal-multiplexer backends + selection; `mux set <name>` persists a choice",
    )
    mux_p.add_argument(
        "action",
        nargs="?",
        choices=("set",),
        help="set: persist a backend choice into .bmad-loop/policy.toml",
    )
    mux_p.add_argument("name", nargs="?", help="backend name to persist (see the listing)")
    mux_p.add_argument(
        "--clear",
        action="store_true",
        help="with set: remove the persisted choice (back to auto-select)",
    )
    mux_p.add_argument(
        "--force",
        action="store_true",
        help="with set: persist a name not registered in this process (e.g. a plugin "
        "backend that only registers on the target machine)",
    )

    plugins_p = add(
        "plugins",
        cmd_plugins,
        "list plugins + trust grants; `plugins enable|accept|revoke <name>` manages a "
        "project plugin's out-of-tree grant",
    )
    plugins_p.add_argument(
        "action",
        nargs="?",
        choices=("list", "enable", "accept", "revoke"),
        help="list (default); enable: grant a project plugin's current contents; "
        "accept: re-pin a granted plugin that changed (lists what changed); "
        "revoke: drop a grant",
    )
    plugins_p.add_argument("name", nargs="?", help="plugin name (see the listing)")
    machine.add_json_flag(plugins_p, "plugin roster and trust grants")

    add(
        "adapters",
        cmd_adapters,
        "list registered coding-CLI adapter kinds + which profiles select them",
    )

    probe_p = add(
        "probe-adapter",
        cmd_probe,
        "collect + sanitize adapter-finalization data for a coding CLI",
        aliases=["collect-adapter-data"],
    )
    probe_p.add_argument(
        "cli",
        help="CLI profile name (claude | codex | gemini | copilot | antigravity | custom; "
        "opencode-http is HTTP-driven — nothing to probe)",
    )
    probe_p.add_argument(
        "--probe",
        action="store_true",
        help="opt-in LIVE capture: launch one trivial content-free turn in a temp "
        "workspace (codex: a stable per-user probe workspace you trust once) and "
        "capture real hook payloads (default: zero-launch scan)",
    )
    probe_p.add_argument(
        "--transcript", help="exact transcript file to inspect (overrides discovery)"
    )
    probe_p.add_argument(
        "--session-dir", help="dir to glob for the newest transcript (custom CLIs)"
    )
    probe_p.add_argument("--binary", help="binary name for a CLI with no profile yet")
    probe_p.add_argument("--model", help="model passed to the probe turn (probe mode)")
    probe_p.add_argument(
        "--workspace",
        metavar="PATH",
        help="also report (read-only) whether PATH is in the profile's declared "
        "workspace-trust list ([workspace_trust]); exit 1 unless trusted",
    )
    probe_p.add_argument(
        "--timeout", type=float, default=90, help="probe turn timeout (default: 90s)"
    )
    probe_p.add_argument(
        "--out",
        help="write the output (report, or the JSON document with --json) to this file instead of stdout",
    )
    machine.add_json_flag(probe_p, "probe finding")
    probe_p.add_argument("--keep-temp", action="store_true", help=argparse.SUPPRESS)

    run_p = add("run", cmd_run, "run the orchestration loop")
    run_p.add_argument(
        "--spec",
        metavar="FOLDER",
        help="force stories mode: dispatch the epic spec folder's stories.yaml by "
        "folder+id (overrides [stories].source)",
    )
    run_p.add_argument(
        "--epic",
        type=_epic_selector,
        help="only stories from this epic: its number (sprint mode); its id, slug "
        "or epic-<slug> (tickets mode)",
    )
    run_p.add_argument(
        "--story",
        help="story: E-S / E.S (split suffix ok, e.g. 2-6a), a slug fragment, "
        "or full key (sprint mode); a story id (stories mode); a ticket ref "
        "(tickets mode)",
    )
    run_p.add_argument("--max-stories", type=int, help="stop after N stories")
    run_p.add_argument("--dry-run", action="store_true", help="print the plan, spawn nothing")
    run_p.add_argument("--run-id", help=argparse.SUPPRESS)  # pre-assigned id (used by the TUI)
    # A parallel fan-out WORKER run (`workerrun`), spawned by its coordinator: the
    # coordinator's run id, the one ticket unit and the pinned dispatch base sha.
    # Hidden — never an operator surface; `_worker_args` validates the triple.
    run_p.add_argument("--worker-of", help=argparse.SUPPRESS)
    run_p.add_argument("--worker-unit", help=argparse.SUPPRESS)
    run_p.add_argument("--worker-base", help=argparse.SUPPRESS)

    sweep_p = add("sweep", cmd_sweep, "triage + execute open deferred-work.md entries")
    sweep_p.add_argument(
        "--no-prompt",
        action="store_true",
        help="unattended: skip decision prompts, run only decision-free bundles",
    )
    sweep_p.add_argument(
        "--decisions-only",
        action="store_true",
        help="triage + answer decisions + record them; run no bundles",
    )
    sweep_p.add_argument("--max-bundles", type=int, help="override [sweep] max_bundles")
    selectors = sweep_p.add_mutually_exclusive_group()
    selectors.add_argument(
        "--only",
        metavar="DW-ID,...",
        help="triage only the named open DW-<n> entries",
    )
    selectors.add_argument(
        "--min-severity",
        choices=("low", "medium", "high", "critical"),
        help="triage open entries at this severity or higher",
    )
    sweep_p.add_argument(
        "--repeat",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="override [sweep] repeat: after a cycle completes, re-triage and continue "
        "on newly deferred work until nothing addressable completes",
    )
    sweep_p.add_argument("--max-cycles", type=int, help="override [sweep] max_cycles")
    sweep_p.add_argument(
        "--dry-run",
        action="store_true",
        help="list open ledger entries, spawn nothing; with --archive: list the "
        "entries that would move, write nothing",
    )
    sweep_p.add_argument(
        "--archive",
        action="store_true",
        help="move closed (status: done <ISO date>) deferred-work entries to a "
        "sibling deferred-work-archive.md, leaving a minimal stub in the live "
        "ledger; use --before DATE to archive only entries closed before that "
        "date, and --dry-run to preview",
    )
    sweep_p.add_argument(
        "--before",
        metavar="DATE",
        help="with --archive: archive only entries closed before this ISO date",
    )
    sweep_p.add_argument("--run-id", help=argparse.SUPPRESS)  # pre-assigned id (used by the TUI)

    resume_p = add("resume", cmd_resume, "resume a paused run")
    resume_p.add_argument("run_id")
    resume_p.add_argument(
        "--accept-baseline",
        action="store_true",
        help="adopt the current HEAD as the new baseline of every in-place story this "
        "resume restarts, so commits above the old baseline are kept instead of being "
        "parked on attempt-preserve/* and reset over. It adopts EVERYTHING at HEAD, "
        "including any commits the interrupted attempt made, and treats every current "
        "untracked file as pre-existing (never cleaned) — check "
        "`git log <baseline>..HEAD` first. Uncommitted tracked changes still follow "
        "the normal rollback. The flag applies to this resume only, but an adopted "
        "baseline stays adopted if that resume then pauses. Not needed right after "
        "`resolve`, whose re-arm already advances the baseline; commits made after a "
        "`resolve --no-resume` re-arm still need it",
    )

    resolve_p = add(
        "resolve", cmd_resolve, "resolve a CRITICAL escalation interactively, then re-arm + resume"
    )
    resolve_p.add_argument("run_id")
    resolve_p.add_argument("--story", help="story key to resolve (default: the paused one)")
    resolve_p.add_argument(
        "--no-interactive",
        dest="interactive",
        action="store_false",
        help="skip the resolve agent (spec already fixed by hand); just re-arm + resume. "
        "With --abandon, skips its confirm",
    )
    resolve_mode = resolve_p.add_mutually_exclusive_group()
    resolve_mode.add_argument(
        "--restore-patch",
        metavar="PATH",
        help="intent-gap patch-restore (#2564): re-arm the spec to `in-review` and "
        "re-apply this saved patch before the re-drive, resuming review on the "
        "attempted change instead of re-implementing (hand-driven; the interactive "
        "agent supplies it via resolution.json)",
    )
    resolve_mode.add_argument(
        "--adopt-branch",
        action="store_true",
        help="finish the escalated story from its kept worktree branch instead of "
        "re-driving it: commit and merge the branch as-is, mark the story done, and "
        "resume. Skips the resolve agent and does NOT re-run review, pre_commit_gate "
        "workflows or the story's own [verify] pass; [verify] still runs on the "
        "integration candidate per [scm] verify_candidate "
        "(worktree isolation only; not for sweep runs)",
    )
    resolve_mode.add_argument(
        "--adopt-result",
        action="store_true",
        help="sweep runs only: for a sweep paused `hook channel silent:` on a triage "
        "task, show the result.json that attempt left behind (path, mtime, size, "
        "sha256, plan summary, full document) and, on an explicit `y`, use it as the "
        "triage plan instead of relaunching triage. The confirm is mandatory: no flag "
        "skips it, and EOF or any other answer declines. The resumed sweep re-checks the "
        "document against the live ledger and pauses `adopt rejected:` if it changed or "
        "no longer fits. No resolve agent runs",
    )
    resolve_mode.add_argument(
        "--reverify",
        action="store_true",
        help="keep a DEFERRED (or environment-fault escalated) story's attempt as it "
        "stands at HEAD — in place, or in its kept worktree unit — plus any uncommitted "
        "changes, and resume by replaying its verification: the [verify] commands "
        "re-run on that work and, when they pass, it is reviewed per policy and "
        "committed (a unit merged) — no dev session and no resolve agent. Fix the "
        "environment first. Not for sweep runs. With --story, a worktree unit is "
        "accepted under any pause; on a FINISHED run, --story names a kept deferred "
        "worktree unit to replay in a new replay run, and the finished run stays "
        "finished (not for stories-mode runs)",
    )
    resolve_mode.add_argument(
        "--abandon",
        action="store_true",
        help="close an escalated REPLAY run (one minted by `resolve <finished-run> "
        "--reverify`) whose unit is superseded: park uncommitted tracked and untracked "
        "changes (plus the run's own spec/board/ledger copies) on a "
        "refs/attempt-preserve-dirty/*-abandon ref, remove the kept worktree (other "
        "git-ignored files go with it), keep its branch, and record the run finished. Never resumes (not combinable with "
        "--resume/--no-resume); the sprint board and the replayed run are untouched",
    )
    resolve_p.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="--resume: re-arm + resume without prompting; --no-resume: re-arm only "
        "(default: prompt to confirm, then resume)",
    )
    resolve_p.add_argument(
        "--force",
        action="store_true",
        help="proceed when engine liveness is unverifiable (unknown); "
        "a provably-live engine still blocks",
    )
    resolve_p.add_argument(
        "--at-reset",
        action="store_true",
        help="for a run paused on a usage limit the coding CLI waits out (a session-"
        "window reset): wait in this terminal until the recorded reset plus "
        "--margin-min, then re-arm and resume as `--no-interactive --resume` does, "
        "re-taking every check on the run as it then stands. Prints the wake time and "
        "journals the wait (at-reset-wait-start / at-reset-wait-end); no wait when that "
        "time has already passed. Refused with exit 1 before any wait when the run is "
        "not paused on a usage limit, when the limit is a blocking one (credit "
        "exhaustion never auto-resumes: add credits, then resolve), when its reset did "
        "not resolve to a time, or when the reset lies more than [limits] "
        "quota_wait_max_min minutes away (0 = no cap); resolve's other refusals are "
        "also taken before the wait. Ctrl-C during the wait leaves the run paused and "
        "exits 130. Not combinable with --no-resume, --abandon, --restore-patch, "
        "--adopt-branch, --adopt-result or --reverify (exit 2)",
    )
    resolve_p.add_argument(
        "--margin-min",
        type=int,
        metavar="N",
        help="with --at-reset: minutes to wait past the reset before resuming, an int "
        f">= 0 (default: {AT_RESET_DEFAULT_MARGIN_MIN}, so the provider's usage window "
        "has rolled over when the first session starts)",
    )

    decisions_p = add(
        "decisions",
        cmd_decisions,
        "answer deferred-work decisions earlier sweeps left unanswered",
    )
    decisions_p.add_argument(
        "--list",
        action="store_true",
        help="list the pending decisions without answering them",
    )
    machine.add_json_flag(decisions_p, "pending decisions")

    confirm_p = add(
        "confirm",
        cmd_confirm,
        "complete a story parked at awaiting-operator once its external actions are done",
    )
    confirm_p.add_argument(
        "story_key",
        nargs="?",
        help="the parked story to confirm (omit with --list)",
    )
    confirm_p.add_argument(
        "--list",
        action="store_true",
        help="list the parked stories and what each owes, without confirming any",
    )
    confirm_p.add_argument(
        "--yes",
        action="store_true",
        help="skip the per-action acknowledgment prompts",
    )
    confirm_p.add_argument(
        "--reverify",
        action="store_true",
        help="re-run the project's [verify] commands first; a failure blocks the confirmation",
    )
    machine.add_json_flag(confirm_p, "stories awaiting operator actions")

    list_p = add("list", cmd_list, "list runs/sweeps with their short ref", aliases=["ls"])
    machine.add_json_flag(list_p, "run listing")

    status_p = add("status", cmd_status, "show run + sprint state")
    status_p.add_argument("run_id", nargs="?")
    machine.add_json_flag(status_p, "run state")

    diag_p = add(
        "diagnose",
        cmd_diagnose,
        "emit a sanitized diagnostic dump of a run/sweep to hand to maintainers",
        aliases=["diag"],
    )
    diag_p.add_argument("run_id", nargs="?", help="run ref (default: latest)")
    diag_p.add_argument("--all", action="store_true", help="dump every run in the project")
    diag_p.add_argument(
        "--out",
        help="write the output (report, or the JSON document with --json) to this file instead of stdout",
    )
    machine.add_json_flag(diag_p, "diagnostic dump")
    diag_p.add_argument(
        "--max-journal-entries",
        type=int,
        default=200,
        metavar="N",
        help="cap of fully-scrubbed journal entries per run (0 = histogram only; default 200)",
    )
    # Hidden: writes the alias->original map locally for the dump's author. Never
    # shareable — it reverses the pseudonyms.
    diag_p.add_argument("--legend", help=argparse.SUPPRESS)

    attach_p = add(
        "attach",
        cmd_attach,
        "attach to a run's live agent session or control window (--story: a parallel run's worker)",
    )
    attach_p.add_argument("run_id", nargs="?")
    attach_p.add_argument(
        "--story",
        metavar="KEY",
        help="attach to the worker run building this story in a parallel run",
    )

    stop_p = add("stop", cmd_stop, "stop a live run: its engine, agent session and any worker runs")
    stop_p.add_argument("run_id")
    stop_grp = stop_p.add_mutually_exclusive_group()
    stop_grp.add_argument(
        "--graceful",
        action="store_true",
        help="instead of the default hard stop, let the in-flight story or bundle finish "
        "through commit (a parallel run admits nothing new, lets its running worker runs "
        "settle and lands what it can; a worker that pauses, such as on a usage limit, "
        "or fails leaves the run paused instead), then stop resumably; also suppresses "
        "pending auto-sweeps",
    )
    stop_grp.add_argument(
        "--cancel-graceful",
        action="store_true",
        help="cancel a pending --graceful request (the run keeps going)",
    )

    delete_p = add("delete", cmd_delete, "delete a run directory")
    delete_p.add_argument("run_id")
    delete_p.add_argument(
        "--force", action="store_true", help="stop the run first if it is still live"
    )

    archive_p = add(
        "archive",
        cmd_archive,
        "compress a run into .bmad-loop/archive and remove it; "
        "for ledger archiving see `sweep --archive`",
    )
    archive_p.add_argument("run_id")
    archive_p.add_argument(
        "--force", action="store_true", help="stop the run first if it is still live"
    )

    cleanup_p = add(
        "cleanup", cmd_cleanup, "remove tmux sessions/windows for finished or stopped runs"
    )
    cleanup_p.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be removed without killing anything",
    )
    machine.add_json_flag(cleanup_p, "sessions and ctl windows removed, or that would be")

    clean_p = add(
        "clean",
        cmd_clean,
        "reclaim disk from concluded runs (tear down leaked worktrees, trim/archive per [cleanup])",
    )
    clean_p.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be reclaimed without removing anything",
    )
    clean_p.add_argument(
        "--keep",
        action="append",
        metavar="RUN_ID",
        help="run id to never touch (repeatable; e.g. a finished run whose Editor is still live)",
    )
    clean_p.add_argument(
        "--retain",
        type=int,
        metavar="N",
        help="keep the newest N concluded runs whole (overrides [cleanup] run_retention)",
    )
    clean_p.add_argument(
        "--hard",
        action="store_true",
        help="permanently delete runs past the retention window instead of archiving them",
    )
    machine.add_json_flag(clean_p, "what was reclaimed, or would be")

    tui_p = add(
        "tui",
        cmd_tui,
        "interactive dashboard (needs `uv tool install 'bmad-loop[tui]'`)",
    )
    tui_p.add_argument(
        "--low-frame-rate",
        action="store_true",
        help="cap to 15fps + disable animations (TEXTUAL_FPS / TEXTUAL_ANIMATIONS) — "
        "fixes repaint tearing over slow/SSH links; also settable via [tui] low_frame_rate",
    )

    # Registered directly rather than through `add()`: `relay` takes no --project.
    # It is handed a run directory by the engine (via the session env) and must
    # work with no project state at all — see the dispatch below.
    relay_p = sub.add_parser(
        "relay",
        help="write one session event file from a coding-CLI hook payload on stdin "
        "(a hook target for machines, not a command to run by hand)",
    )
    relay_p.add_argument(
        "event",
        nargs="?",
        default="Unknown",
        help="canonical event name (Stop, SessionStart, …); the hooks always pass one",
    )
    relay_p.set_defaults(func=cmd_relay)

    args = parser.parse_args(argv)
    # Applied ahead of everything below, the relay branch included, so every later
    # reader (`runs.state_root`, `_configure_mux`'s registry decision, the env a
    # coding-CLI window is pinned from) sees what the launcher resolved, exactly as
    # if inheritance had delivered it. Refused when not absolute: the variable has
    # the same rule (`runs.state_root` judges it with `os.path.isabs` on the raw
    # string), and a relative root names a different directory per working
    # directory. The registry root is set only; `_configure_mux` still decides
    # whether it is honoured (`runs.resolve_psmux_registry_root`), and judges it
    # with `Path.is_absolute` for the reason given there.
    # Both are validated before either is set, so a refused one leaves this
    # process's environment exactly as it found it.
    if args.state_root is not None and not os.path.isabs(args.state_root):
        parser.error(f"--state-root must be absolute: {args.state_root!r}")
    if args.registry_root is not None and not Path(args.registry_root).is_absolute():
        parser.error(f"--registry-root must be absolute: {args.registry_root!r}")
    if args.state_root is not None:
        os.environ[envvars.STATE_DIR] = args.state_root
    if args.registry_root is not None:
        os.environ[runs.PSMUX_DATA_DIR] = args.registry_root
    # `relay` dispatches HERE, ahead of everything below, and the placement is the
    # contract rather than an optimization. A coding CLI runs `bmad-loop relay Stop`
    # inside the session whose completion it reports, and a hook that exits non-zero
    # is surfaced by several hosts as a failed tool call in that session — so the
    # `except` arms below, which print `error: …` and return 1 (or 130), are exactly
    # the outcome the hook contract forbids. `_configure_mux(_project(args))` is
    # skipped for the same reason and one more: relay touches neither mux nor policy,
    # and a project whose policy.toml is broken must still be able to report that its
    # session stopped. `cmd_relay` is total, so nothing is lost by not wrapping it.
    if args.func is cmd_relay:
        return cmd_relay(args)
    if args.displaced_registry_root:
        # The launcher's displaced psmux registry, forwarded because its detached
        # child inherits the derived root and so displaces nothing of its own —
        # without it a TUI-launched resume or cleanup never sweeps the operator's
        # pre-#537 registry. Recorded HERE, ahead of `_configure_mux`, because the
        # record is first-wins (`note_displaced_registry`) and the export inside
        # `_configure_mux` records what it displaces. The value comes from the launcher's own process record, never
        # from policy.toml, and every kill in a legacy registry stays tag-proven, so
        # the option gives a caller no reach beyond setting PSMUX_DATA_DIR itself.
        # After the relay branch, which ignores it: a hook must never exit 2.
        if not Path(args.displaced_registry_root).is_absolute():
            parser.error(
                f"--displaced-registry-root must be absolute: {args.displaced_registry_root!r}"
            )
        from .adapters.psmux_backend import note_displaced_registry

        note_displaced_registry(args.displaced_registry_root)
    global _ctl_minted
    _ctl_minted = bool(args.ctl_launch)
    try:
        # Install the policy [mux] backend choice before dispatch: several
        # handlers (probe/diagnose/attach/stop/cleanup/tui) reach the mux
        # without ever loading policy, so this is the one reliable seam.
        _configure_mux(_project(args))
        if args.ctl_launch and args.func in (cmd_resume, cmd_resolve):
            return _drive_ctl_launch(args)
        return args.func(args)
    except (
        bmadconfig.BmadConfigError,
        sprintstatus.SprintStatusError,
        policy_mod.PolicyError,
        verify.GitError,
        worksource.SourceNotRunnable,
        worksource.UnknownSource,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    except KeyboardInterrupt:
        # Ctrl+C on the residual surface outside engine.run() (config load, engine
        # construction, a handler with no run loop). A KeyboardInterrupt is a
        # BaseException, so the broad `except Exception` below never caught it.
        # Uncaught it already ends at 130 — CPython re-raises SIGINT (128+2) — but as
        # death-by-signal with a bare traceback dumped after any partial --json stdout.
        # Catch it for a clean, intentional exit(130): one line on stderr, nothing on
        # stdout. The in-run interrupt is engine.run()'s own clean RunStopped (see
        # engine.py) and never reaches here.
        print("interrupted", file=sys.stderr)
        return ExitCode.INTERRUPTED
    except Exception as e:
        # backstop for the residual surface outside engine.run() (config load,
        # engine construction, render/notify): never let an unexpected exception
        # die to the parked control pane with a bare traceback.
        print(f"error: {e}", file=sys.stderr)
        return ExitCode.FAILURE
    finally:
        _ctl_minted = False


if __name__ == "__main__":
    sys.exit(main())
