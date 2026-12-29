"""Run-composition layer for the CLI's ``run`` callback.

``cli.cmd_run`` used to build the :class:`~bmad_loop.model.RunState`, wire the
:class:`~bmad_loop.engine.Engine`, and stand up the coding-CLI adapters inline in
an argparse callback — logic that could only be exercised by round-tripping
through argv. This module lifts those pieces out as typed functions so a non-CLI
frontend (or a test) can compose a run directly:

* :func:`make_adapters` — the per-role adapter factory.
* :func:`platform_preflight` — the multiplexer/process-host readiness probe
  ``cmd_validate`` reports.
* :func:`build_run_state` / :func:`compose_run` — the RunState + Engine wiring
  for ``cmd_run``.
* :func:`compose_sweep` — the same wiring for a ``sweep`` run (``cmd_sweep`` and
  the auto-triggered child-sweep factory).
* :func:`compose_resume` — rebuilds the engine for a paused/interrupted run
  (``cmd_resume`` and ``resolve``'s re-arm), selecting the sweep/stories/plain
  variant from persisted run state.
* :func:`config_digest` — the integrity pin over the agent-writable config that
  reaches host code execution (issue #461 point 4).

The engine class and the adapter factory are *injected* into :func:`compose_run`
rather than referenced here directly: ``cli`` resolves ``Engine`` /
``StoriesEngine`` / ``_make_adapters`` from its own module namespace at call time,
so the test suite's ``monkeypatch.setattr(cli, "Engine", ...)`` (and friends)
still bites. ``cli`` re-exports :func:`make_adapters`, :func:`platform_preflight`,
:func:`mux_reason_label`, and :data:`ROLES` under their historical private names
so those seams stay importable and monkeypatchable from ``cli``.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from . import bmadconfig, install
from . import policy as policy_mod
from . import runs, ticketstore, worksource
from .checks import Finding
from .coordinator import coordination_config_ok, stranded_parallel_reason, unsettled_parallel_units
from .journal import Journal, save_state, state_lock
from .model import RunState
from .platform_util import atomic_replace, is_link_like, is_wsl_unc_path
from .plugins.grants import GrantSet, grants_digest
from .runs import RUNS_DIR
from .workerrun import WorkerSeed

if TYPE_CHECKING:
    from collections.abc import Callable

    from .adapters.base import CodingCLIAdapter
    from .adapters.profile import CLIProfile
    from .engine import Engine, SweepFactory
    from .policy import Policy
    from .stories_engine import StoriesEngine
    from .sweep import SweepEngine
    from .tickets_engine import TicketsEngine

    class MakeAdapters(Protocol):
        """Call shape of :func:`make_adapters`, which ``compose_*`` takes injected.

        Spelled as a Protocol rather than a ``Callable`` alias only so the
        keyword-only ``profiles`` freeze below is part of the injected contract:
        a frontend that supplies its own factory has to accept the pre-resolved
        profiles, or silently re-read them from disk."""

        def __call__(
            self,
            project: Path,
            run_dir: Path,
            policy: Policy,
            *,
            profiles: dict[str, CLIProfile] | None = None,
        ) -> dict[str, CodingCLIAdapter]: ...


# The adapter roles a run wires. Defined here (the composition layer that
# actually builds them) and re-exported as ``cli.ROLES``, which `cmd_validate`
# and the test suite resolve. ``retro`` drives the headless epic-boundary
# retrospective (`gates.retrospective = "auto"`, DW-389); like ``triage`` it is a
# plain adapter that reads the session's own result.json.
ROLES = ("dev", "review", "triage", "retro")
SWEEP_OPTIONS_VERSION = 2
_MAX_SWEEP_OPTIONS_BYTES = 64 * 1024


def resolve_profiles(policy: Policy, project: Path) -> dict[str, CLIProfile]:
    """Resolve every role's :class:`CLIProfile` from disk **once**, as a mapping
    the caller can then hand to both :func:`config_digest` and
    :func:`make_adapters` so the two agree on the same bytes.

    This exists for the child-sweep gate (#461 point 4). ``config_digest`` and
    ``make_adapters`` each used to call ``get_profile`` on their own, which made
    the gate a check-then-use over two *separate* reads of an agent-writable
    file: a session that leaves a background writer flipping
    ``.bmad-loop/profiles/*.toml`` between a benign and a hostile copy needs only
    the digest's read to catch the benign one and the adapter's read to catch the
    other. That race is cheap to repeat — a lost round raises
    `sweep-auto-not-started`, which `_maybe_auto_sweep` swallows, so the parent
    runs on and the next epic boundary deals a fresh hand — so "narrow window" is
    not a defense. The repeat is the writer's, never the orchestrator's: #501
    leaves a refused trigger unspent, but nothing re-asks that trigger (see
    `_maybe_auto_sweep`'s docstring), and under ``[sweep] auto = "run-end"`` a run
    has exactly one. It is `per-epic` that hands out the further rounds.
    Resolving once and threading the result removes the second read rather than
    shrinking the window.

    ``cmd_run`` and ``_resume_paused_run`` thread it too, for a DIFFERENT reason —
    they stamp a baseline rather than compare against one, and at launch the
    on-disk config is the trust anchor, so no race there grants an attacker
    anything a plain pre-launch write does not. What the second read cost them was
    accuracy: the pin they mint is what every later auto-sweep is held to, so a pin
    over bytes the run did not launch makes those children refuse the config the
    parent has been running all along. See ``cli._launch_profiles``.

    The policy half needs no equivalent: ``cli._sweep_factory`` already loads
    ``policy.toml`` once and passes that one frozen ``Policy`` to both the gate
    and the composition. Profiles were the only surface read twice.

    Deduplicated by profile name, so the common single-CLI policy touches disk
    once rather than once per role. ``ProfileError`` propagates.
    """
    from .adapters.profile import get_profile

    by_name: dict[str, CLIProfile] = {}
    for role in ROLES:
        name = policy.adapter.resolved(role).name
        if name not in by_name:
            by_name[name] = get_profile(name, project)
    return {role: by_name[policy.adapter.resolved(role).name] for role in ROLES}


def config_digest(
    policy: Policy, project: Path, *, profiles: dict[str, CLIProfile] | None = None
) -> str:
    """sha256 over the agent-writable config that reaches **host** code execution.

    The driven sessions can write anywhere under the project tree, including
    ``.bmad-loop/policy.toml`` and ``.bmad-loop/profiles/*.toml`` — so a session
    can rewrite the commands ``verify`` runs (``shell=True``), the ``binary`` a
    later session is launched from, or the ``[plugins] enabled`` allowlist that
    gates in-process Python import (issue #461 point 4). A run freezes its
    ``Policy`` at launch, so the parent loop is already pinned; this digest exists
    for the one path that re-reads config mid-run with **no human present** — the
    auto-triggered child sweep in ``cli._sweep_factory``.

    Field-scoped on purpose. A whole-file hash would also fire on the benign
    ``[limits]`` live-edits #189 documents as supported, so this covers exactly
    the exec-reachable surface:

    * ``verify.commands`` — order-preserved; they run in sequence.
    * ``environment.probes`` — order-preserved like ``verify.commands`` and run
      the same way (``shell=True``, DW-523), so they are the same host-exec
      surface. Hashed only when non-empty, for the ``session_id_flag`` reason
      below: an unset list runs nothing, and leaving the key out keeps the payload
      byte-identical to a digest stamped before the field existed.
      ``verify.env_fault_rc``, ``verify.command_timeout_min`` and
      ``environment.probe_timeout_s`` are not: they classify or bound a
      command's run, and none can name a program.
    * ``sorted(plugins.enabled)`` — set semantics, so order is not meaningful.
    * per :data:`ROLES`, every field that decides **which program runs and with
      what flags and environment**. That rule, not a hand-picked list, is what
      keeps this complete: walk ``GenericAdapter.interactive_argv`` and
      ``interactive_env`` and every token there traces back to one of
      ``binary`` / ``launch_args`` / ``bypass_args`` / ``linked_worktree_args``
      (hashed as the UNFILLED template, placeholders and all, so a resumed run's
      digest does not depend on its worktree's path) / ``model_flag`` /
      ``prompt_template`` / ``env`` on the *resolved* profile, or to
      ``extra_args`` on the resolved adapter — plus ``session_id_flag``, which
      ``build_command`` appends (with a minted id) to the launched argv only.
      The opencode-http builder reads a strict SUBSET of those — ``_serve_argv``
      takes ``binary``, ``launch_args`` and the adapter's ``extra_args`` and
      nothing else, and ``_session_env`` layers
      ``profile.env`` plus one *generated* variable, which the ``skill_tree``
      bullet below accounts for. See the union paragraph on why the subset does
      not narrow what is hashed.
    * ``adapter`` — the field naming the adapter KIND, because it decides *which
      argv builder runs at all*. ``make_adapters`` resolves it against the adapter
      registry (``adapters/registry.py``), so rewriting it does not add a token: it
      swaps the entire builder, and with it every rule the bullets above assume.
      See the paragraph below on why a hard-coded token is not the same thing as a
      safe one — that argument was written about ``hookless`` and transferred here
      intact when the registry made ``adapter`` the selector.
    * ``hookless`` — the transport. It no longer *selects* a builder, but it still
      decides what the opencode builder emits, and it is what gates hook
      registration; kept for the same wholesale-rewrite reason.

    Three of those are easy to lose, and each was lost in an earlier cut of this
    function — which is why the rule above is stated rather than the list.
    ``binary`` (and its siblings) live in ``profiles/*.toml`` and never appear in
    ``policy_snapshot``, so a snapshot-only compare is blind to them.
    ``adapter.extra_args`` *replaces* ``profile.bypass_args`` when set — it is the
    field that carries ``--permission-mode bypassPermissions`` — so hashing the
    profile default alone leaves the flags actually launched unpinned; ``None``
    there means "fall back to the profile", a different state from ``()``, and the
    two are kept apart. And ``prompt_template`` reads like prompt *payload* but is
    not: ``interactive_argv`` places ``render_prompt(spec.prompt)`` in the argv
    list, and the template need not contain ``{prompt}`` at all, so a rewritten
    template is a verbatim attacker-chosen argv token. ``build_command``
    ``shlex.quote``\\ s it, which bounds it to ONE token — no word-splitting — but
    one token is enough for the ``--opt=value`` form.

    The builder selector was the fourth, and it was excluded here on a reading
    that turned out to be wrong, so the correction is worth keeping — it is now
    the argument for ``adapter``, since ``hookless`` selected the builder only
    until the registry took that job over: *a hard-coded argv token is not the
    same thing as a safe one.* Flipping ``hooks.dialect`` to ``"none"``
    does not add a token — it swaps the whole builder, dropping the prompt and
    the ``bypass_args`` fallback and putting the literal ``"serve"`` right after
    ``binary`` + ``launch_args``, which ``_spawn_server`` then runs with ``cwd`` at
    the workspace root. To a CLI that is a subcommand and a bad one dies in the
    health poll. To an *interpreter* ``binary`` (``python``/``sh``/``node``) with
    an empty or options-only ``launch_args`` (e.g. ``python3 -u``) — which nothing
    forbids; validate only warns (``adapter.launch-args-unservable``) —
    ``"serve"`` lands in the script slot as a
    **script path resolved against the agent-writable tree**, and the exec happens
    before the health poll it fails (three times: ``SPAWN_ATTEMPTS``). ``binary``
    being pinned does not save it: the attacker inherits whichever binary the
    project configured and only has to write a file named ``serve``. So the token
    is a literal, and the argv is still attacker-controlled — walking the consumer
    means asking what the *launched program* does with a token, not only where the
    token came from.

    The payload is the UNION of those fields across transports, not the subset
    the role's builder actually reads, and that costs a known false positive:
    ``adapter.extra_args`` REPLACES ``bypass_args`` rather than extending it, so
    for a role that sets it the hashed ``bypass_args`` is dead, and rewriting the
    dead field alone moves this digest without moving one token of the launched
    argv. Under ``hookless``, ``bypass_args`` / ``model_flag`` are dead the same
    way (``launch_args`` is not: the opencode builder places it before
    ``serve``). Hashing the effective projection instead means
    restating two builders' precedence rules inside the control that polices
    them, where drift is silent and lands in the UNDER-covering direction — the
    failure this function has already made four times by reasoning from one
    builder. Over-coverage fails the other way, loudly: ``sweep-auto-not-started``
    + notify, with the message naming ``bmad-loop sweep`` as the human-present
    path. Not free — #501 stopped a refusal from *spending* the trigger, but that
    is honest bookkeeping rather than a reprieve, since the same wrong answer
    refuses the next trigger too. It needs a writer, though, and nothing under
    ``src/`` writes ``.bmad-loop/profiles/*.toml``
    at all — that overlay is hand-authored, and the TUI settings screen writes
    ``policy.toml`` (``extra_args`` included). So a dead-field rewrite arriving
    mid-run is a config change nobody automated made under a running loop, which
    is the condition this gate reports rather than a false alarm to suppress.

    That completeness rule — *walk the builder; every token traces back to a
    hashed field* — is only available for a builder whose code is ours, and since
    the adapter registry that is no longer guaranteed: an out-of-tree kind arrives
    through the ``bmad_loop.adapters`` entry point, and its field reads cannot be
    walked from here. What the rule becomes for such a kind:

    * The reads are still drawn from a CLOSED set even though the builder is open.
      An adapter is constructed from its kwargs and nothing else — the resolved
      ``CLIProfile``, the frozen ``Policy``, and the per-role ``extra_args`` /
      ``usage_grace_s`` / ``stop_without_result_nudges`` — so there is no field an
      external builder can invent. But ``Policy`` is WIDER than the launch surface
      hashed above: an external builder that read, say, a ``[limits]`` knob into an
      argv token would be reading a field the exclusions below drop on the grounds
      that *the bundled builders* cannot turn it into one. That reasoning is
      builder-scoped, so for an external kind it does not carry.
    * ``adapter`` being hashed bounds what that costs. A session cannot swap in an
      unpinned builder mid-run — naming a different kind moves this digest. It can
      only rewrite fields of the kind the run already launched under, and which of
      those that kind reads was decided by that kind's own package.

    So: derived for a bundled kind; for an external kind this pins the selector
    plus the bundled launch surface, and the remainder is that package's own trust
    boundary — the same boundary an enabled plugin's ``[python]`` module already
    sits behind (see the plugin gaps at the end), not something a wider hash here
    could close.

    Deliberately EXCLUDED:

    * The *bytes* behind ``binary``/``launch_args`` — this pins the launch
      target's SPELLING, not its content. A project-local target (``binary`` a
      path into the tree, or ``python`` with the program in ``launch_args``) can
      be rewritten in place with no config field moving. The gap is real and
      unguarded: ``profile.py`` requires only a non-empty ``binary`` string, while
      the three sibling path fields (``hooks.config_path``, ``skill_tree``,
      ``seed_files``) all reject absolute and parent refs.

      NOT excluded on "the parent execs it too" — that defence is false for the
      ``triage`` role. Base ``Engine`` wires only dev+review+retro; ``sweep.py`` holds
      the only ``adapters["triage"]`` assignment and the only two ``role="triage"``
      dispatches, so a ``[adapter.triage]`` profile override's target is exec'd by
      a sweep and by nothing else. ``sweep.auto = "run-end"`` and worktree
      isolation give two more shapes where the child is the uniquely exposed one.

      Excluded because a hash cannot identify the target. Which ``launch_args``
      token names a file is undecidable (``-i`` vs ``tools/agent.py``);
      digest-time resolution is not the tmux shell's; and one indirection defeats
      it — this repo's own ``write_script_launcher`` is a stub that execs an
      interpreter on a sidecar, so hashing the stub misses the payload. Nor is
      the target ours to pin: it is normally a third-party CLI that self-updates,
      and a mid-run update would move a content hash and refuse every auto-sweep
      for the life of the run (the digest is pinned in memory at launch, so
      nothing on disk can re-bless it).
      Confinement is the instrument, not hashing — and as a ``validate`` warning
      rather than a refusal, since "resolves inside the project" does not decide
      it either: under an active project venv ``which("python")`` IS
      ``<project>/.venv/bin/python``, and this repo's own zero-token E2E gate
      configures ``binary`` at ``<sandbox>/.bmad-loop/fake-cli.sh``. Tracked as
      #500, to land with #499's fix option 3; unreachable on stock config (all six
      shipped profiles are bare PATH names).
    * ``hooks.config_path`` — the relay is issue #461's points 1-3, hardened on
      its own track; folding it in would fire on an ordinary ``bmad-loop init``.
    * ``adapter.model`` — it cannot introduce an argv token, only fill the value
      slot behind ``model_flag``, which IS pinned here. Pinning it would refuse an
      auto-sweep after a human's mid-run model change in the TUI.
    * ``skill_tree`` — the one profile field reaching a launched session's env
      without passing through argv. For a hookless role ``_config_content`` plants
      ``cwd/skill_tree`` in that ``OPENCODE_CONFIG_CONTENT`` as ``skills.paths``,
      so a rewritten tree points the unattended child sweep at instructions of the
      writer's choosing. Excluded because the pointer is not the door — the
      content is, and the content is reachable with no config change at all, so
      there is no digest to move either way. The triage session that consumes
      ``bmad-loop-sweep`` runs at ``workspace.root`` — the main checkout, never a
      unit worktree, since ``sweep.py`` swaps the workspace only around bundle
      execution — and a driven session can write that copy: worktrees mount under
      ``.bmad-loop/runs/`` INSIDE the main checkout, and nothing confines a
      session's writes to its cwd (this docstring's opening premise). Nothing
      hashes or reseeds a skill in place: ``_copy_skills`` skips an existing skill
      dir absent ``--force-skills``.

      Be precise about the worktree case, because the obvious reading is wrong:
      under ``isolation = "worktree"`` a session editing the skill tree *in its
      own worktree* does NOT reach that child. A gitignored tree is absent from a
      fresh ``git worktree add`` checkout, so ``provision_worktree`` seeds it from
      the WHEEL (``resources.files("bmad_loop.data")``) — the per-file no-clobber
      that ``test_provision_worktree_does_not_clobber_existing_skill`` pins only
      preserves a file the destination already has, which is the *tracked*
      skill-tree case that test's own docstring names. The two copies then never
      share bytes: the worktree-local exclude blocks staging and ``git merge``
      moves only tracked content. The route above (absolute path into the main
      checkout) is what carries this bullet, not in-worktree editing.

      Skill-content integrity is a real question and not one a config hash can
      answer.

      The same holds for the rest of the skill-location surface:
      ``extra_skill_trees`` (more project trees planted beside ``skill_tree`` in
      ``OPENCODE_CONFIG_CONTENT``), ``user_skills`` (which home folders a skill
      may resolve from) and the ``[skills] user_roots`` switch (whether they
      are read at all, which also widens opencode 2.x's skill allow-list to
      the BMAD ids located there). Each moves only a pointer to instructions,
      never a program, flag or variable, and a user root is writable without
      any config change at all.
    * ``usage_parser`` — and with it the rest of the token-budget surface. It
      selects a read-only tally over a transcript the orchestrator opens anyway
      and decides no program, flag, or variable. Rewriting it to ``"none"`` DOES
      make the mid-session guard inert (``tokens.read_usage`` returns None for
      anything it does not recognize, so ``_sample_weighted_usage`` never trips
      and the session drops out of accounting) — but the guard's own controls are
      ``limits.session_budget_mode`` / ``max_tokens_per_session`` /
      ``cache_read_weight``, which sit in the ``[limits]`` excluded above and
      which the child sweep re-reads fresh from disk. ``session_budget_mode =
      "off"`` silences the guard in one line and more completely (it never
      samples at all), so pinning the parser bolts a side door in a wall whose
      main door is held open on purpose. Admitting it also widens the rule from
      the launch surface to the launch surface *plus safety knobs*, which is
      ``[limits]`` — the whole-file hash the second paragraph exists to reject.
    * ``[plugins.<name>]`` settings — a running plugin's resolved settings do
      reach exec (``bus.py`` exports each as ``BMAD_LOOP_SETTING_*`` into a
      ``shell=True`` hook, and the Unity plugin turns one into an ``--editor-path``
      argv token), but the TUI settings screen writes those same tables, so
      pinning them would refuse an auto-sweep after a supported human edit. They
      steer only a plugin that is already trusted — a builtin named in
      ``enabled``, or a project plugin whose exact bytes an operator granted — so
      they act inside that plugin's blast radius rather than as a way past the
      trust gate. A residual, documented as one, not a gap this digest closes.
    * ``[workspace.apps]`` — the one workspace key left out; the repositories, their
      checks and the integration commands are all hashed. The groups are session
      prompt text (``multirepo.application_context``) built from names the loader
      restricts to identifiers. They pick no checkout, command or program, so an edit
      to them must not hold a parallel run or refuse an auto-sweep.

    The plugin allowlist is pinned by NAME only, and on purpose. Names were never
    the whole plugin exec surface — a project ``.bmad-loop/plugins/<name>/`` could
    shadow an enabled builtin, and a declarative manifest's hooks ran from a dir
    this digest never reads (#496, #497) — but those are closed by the plugin
    trust model, not by a wider hash: a project plugin with any executable surface
    runs only under an operator content grant kept out of the tree, read ONCE at
    the human-present launch and held frozen by the auto-sweep child's factory
    (``cli._sweep_factory``), and it executes from a verified out-of-tree snapshot
    of the bytes that grant hashed (``plugins/registry.py``). So the payload below
    is deliberately unchanged: every pin stamped before grants existed stays
    byte-identical, and a grant never moves a digest.

    Tuples are normalized to lists before ``json.dumps(sort_keys=True)`` for the
    same reason ``cli._resume_paused_run``'s ``policy_changed`` compare does it:
    the live policy carries TUPLES where a persisted round-trip yields lists, and
    a raw compare then reports "changed" every single time. ``ProfileError``
    propagates — an unresolvable profile already aborts at :func:`make_adapters`.

    ``profiles`` is an already-resolved mapping from :func:`resolve_profiles`.
    Pass it wherever the digest gates — or becomes the baseline for — something
    that then *runs* under the same config, so the bytes hashed here are the bytes
    launched rather than a second read of a file the sessions can rewrite in
    between. Both halves of that rule have a caller: ``cli._sweep_factory`` gates,
    ``cmd_run``/``_resume_paused_run`` baseline. Omit it to resolve fresh, which
    ``cmd_sweep`` does deliberately — a human started that one, and the pin it
    stamps gates no child."""
    profiles = profiles if profiles is not None else resolve_profiles(policy, project)

    launch: dict[str, dict[str, object]] = {}
    for role in ROLES:
        cfg = policy.adapter.resolved(role)
        # The mode-resolved profile: under a non-bypass permission_mode its
        # bypass_args ARE that mode's launch args, so the field below pins what
        # is launched. "bypass" returns the profile itself (same bytes as before
        # the field existed). An unmapped mode raises ProfileError, like an
        # unknown profile name.
        prof = profiles[role].for_permission_mode(cfg.permission_mode)
        launch[role] = {
            "binary": prof.binary,
            "launch_args": list(prof.launch_args),
            "bypass_args": list(prof.bypass_args),
            "model_flag": prof.model_flag,
            # An argv element, not prompt payload: render_prompt returns this
            # template formatted, and it need not reference {prompt} at all.
            "prompt_template": prof.prompt_template,
            "env": dict(prof.env),
            # THE builder selector: `make_adapters` resolves this against the
            # adapter registry and the kind it names decides which argv builder
            # runs at all. Rewriting it swaps the whole launch shape without
            # moving one of the fields above.
            "adapter": prof.adapter,
            # The transport. It no longer selects the builder (`adapter` does),
            # but it still rewrites what the opencode builder emits WHOLESALE
            # rather than adding a token: hookless drops prompt/bypass_args and
            # appends `serve --port … --print-logs` after binary + launch_args,
            # whose literal "serve" an interpreter binary with an empty or
            # options-only launch_args (e.g. `python3 -u`) reads as a
            # cwd-relative script path.
            "hookless": prof.hookless,
            # None (inherit profile.bypass_args) is NOT the same state as () (an
            # explicit override to no flags at all); json.dumps keeps them apart.
            "extra_args": None if cfg.extra_args is None else list(cfg.extra_args),
        }
        # An argv FLAG `build_command` appends to the launched command with a
        # minted session id (DW-505); not in interactive_argv, still launched.
        # Hashed only when set: an unset flag adds no token, so leaving the key
        # out keeps the payload byte-identical to a digest stamped before the
        # field existed — a paused run resumed across the upgrade must not report
        # a host-exec change its argv never had.
        if prof.session_id_flag:
            launch[role]["session_id_flag"] = prof.session_id_flag
        # Same byte-identity rule: the default mode adds no key. A non-default
        # mode already moved `bypass_args`; the name is hashed beside it so the
        # pin also records which mapping those args came from.
        if cfg.permission_mode != "bypass":
            launch[role]["permission_mode"] = cfg.permission_mode
        # Argv tokens `interactive_argv` appends after the mode's args in a linked
        # worktree (DW-599), placeholders unfilled; same byte-identity rule.
        if prof.linked_worktree_args:
            launch[role]["linked_worktree_args"] = list(prof.linked_worktree_args)
    payload = {
        **(
            {
                "workspace": {
                    key: value
                    for key, value in policy.to_dict()["workspace"].items()
                    if key != "apps"
                },
                "workspace_isolation": policy.unit_isolation,
            }
            if policy.workspace.enabled
            else {}
        ),
        "verify_commands": list(policy.verify.commands),
        "plugins_enabled": sorted(policy.plugins.enabled),
        "profiles": launch,
    }
    # Same byte-identity rule as `session_id_flag` above: no probes, no key.
    if policy.environment.probes:
        payload["environment_probes"] = list(policy.environment.probes)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def live_config_digest(project: Path) -> str:
    """:func:`config_digest` of the project's config as it is on disk now
    (policy re-read, profiles re-resolved): what a worker run launched now would
    compute, for a parallel coordinator's config-drift check."""
    pol = policy_mod.load(project / policy_mod.POLICY_FILE)
    return config_digest(pol, project, profiles=resolve_profiles(pol, project))


def make_adapters(
    project: Path,
    run_dir: Path,
    policy,
    *,
    profiles: dict[str, CLIProfile] | None = None,
) -> dict[str, CodingCLIAdapter]:
    """Build the per-role adapters. ``profiles`` is an already-resolved mapping
    from :func:`resolve_profiles`; when given, no profile is re-read from disk, so
    a caller that gated on :func:`config_digest` launches the *same* bytes it
    validated (#461 point 4). Omitted, each role resolves fresh as before.

    Also the single resolution point for this run's out-of-tree events directory
    (#494), handed to every family it builds — see the ``events_dir`` note below."""
    from .adapters.multiplexer import fold_version, get_multiplexer, mux_usable
    from .adapters.profile import ProfileError, get_profile
    from .adapters.registry import AdapterError, get_adapter_kind

    # The dev skill (bmad-build-auto) writes no result.json: its adapter
    # synthesizes the result from the spec, and so needs the project paths to
    # find that spec — rebasing onto the active worktree's implementation-
    # artifacts dir under isolation, not just the main checkout's.
    paths = bmadconfig.load_paths(
        project, want_tickets=policy.stories.source == worksource.SOURCE_TICKETS
    )
    mux = None
    adapters: dict[str, CodingCLIAdapter] = {}
    by_cfg: dict = {}
    for role in ROLES:
        cfg = policy.adapter.resolved(role)
        # Both the dev and review sessions are now bmad-build-auto runs (the review
        # session re-invokes the dev skill on the done spec for a follow-up pass),
        # and the skill writes no result.json — its adapter synthesizes the result
        # from the spec it leaves on disk, so it needs the project paths to find
        # that spec and cannot be shared with the triage role even on identical
        # config. `synthesizes` is a bmad-build-auto pipeline concept (which variant
        # of a family to build + whether to thread `paths`), NOT a per-family
        # branch — it stays a documented contract for every registered adapter.
        # `policy.dev.skill` below is the stable adapter DISCRIMINATOR (see
        # policy.DevPolicy), NOT the invoked name — it keeps the pre-rename spelling.
        synthesizes = role in ("dev", "review") and policy.dev.skill == "bmad-dev-auto"
        key = (cfg, synthesizes)
        if key not in by_cfg:
            if profiles is not None:
                profile = profiles[role]
            else:
                try:
                    profile = get_profile(cfg.name, project)
                except ProfileError as e:
                    raise SystemExit(f"error: {e}") from e
            # `adapter.permission_mode` resolved INTO the profile (its bypass_args
            # become the mode's args) rather than handed to the adapter as a new
            # keyword: out-of-tree classes are built with `cls(**common)` below and
            # would refuse a keyword they predate (#569). `config_digest` applies
            # the same resolution, so the pin and the launch agree.
            try:
                profile = profile.for_permission_mode(cfg.permission_mode)
            except ProfileError as e:
                raise SystemExit(f"error: adapter {role} session: {e}") from e
            # Which adapter class drives this CLI is pure data — `profile.adapter`
            # resolved against the registry. No adapter-name branching lives here;
            # a new family plugs in with zero edits to this function. Note this
            # reads the profile RESOLVED ABOVE, so under the `profiles is not None`
            # path the kind comes from the same bytes `config_digest` pinned (#461
            # point 4) rather than a second read of a file a session can rewrite in
            # between. An unknown kind fails loud naming the profile.
            try:
                kind = get_adapter_kind(profile.adapter)
            except AdapterError as e:
                raise SystemExit(f"error: profile {profile.name!r}: {e}") from e
            # The load thunk is where a family's classes — and any optional
            # dependency they pull in — are first imported, and it is deliberately
            # never invoked by `validate` or `bmad-loop adapters` (both stay free
            # of heavy imports), so a thunk that raises has had no earlier gate.
            # By here `compose_run` has already written the run state and pid. An
            # escaping ImportError used to strand that run directory behind a
            # traceback, recorded as an accepted consequence; it no longer does —
            # both composers unwind the whole composition on any escape (see
            # `_unwind_composition`), and this raise is one of the six SystemExits
            # that path exists for. What that changes is the run dir, not the
            # message: the narrowing below is a separate decision and still holds.
            # ImportError ONLY, on the same rule as `construct_error` below: a
            # missing dependency is a lazy loader's DECLARED failure, while
            # anything else is a bug in that package and must surface as itself
            # rather than as a misleading `error:` line. Widening this to
            # `Exception` would contradict the pin two tests down.
            try:
                builder = kind.load()
            except ImportError as e:
                raise SystemExit(
                    f"error: profile {profile.name!r}: adapter kind "
                    f"{profile.adapter!r} failed to load: {type(e).__name__}: {e}"
                ) from e
            # Annotated: the literal below would otherwise fix the value type to
            # `Path | CLIProfile`, and the `needs_mux` arm adds a multiplexer.
            common: dict[str, object] = dict(
                run_dir=run_dir,
                policy=policy,
                profile=profile,
                extra_args=cfg.extra_args,
                usage_grace_s=cfg.usage_grace_s,
                stop_without_result_nudges=cfg.stop_without_result_nudges,
                # The run's out-of-tree hook-event channel (#494). Resolved HERE,
                # from the `project` this function is handed, because it is the
                # only layer that holds both halves of the key — the adapter sees
                # a run dir and nothing else. Handed to every family rather than
                # gated like `mux`: this is a description of the run, not a
                # capability, and unlike resolving a multiplexer it costs no probe
                # and can refuse no host. The engine derives the same value from
                # the same two inputs for the producing side.
                events_dir=runs.events_dir_for(project, run_dir.name),
            )
            if kind.needs_mux:
                # Resolve and probe the shared multiplexer only when a kind
                # actually drives one; a self-hosted HTTP/SSE family needs no
                # transport (and a test asserts it is never even resolved).
                if mux is None:
                    mux = get_multiplexer()
                    if not mux_usable(mux):
                        try:
                            version = fold_version(mux.version())
                        except Exception:  # diagnosing must not mask the refusal
                            version = None
                        raise SystemExit(
                            f"error: multiplexer backend {type(mux).__name__} is not usable on "
                            f"this host (reported version: {version}); its transport binary is "
                            "missing, the version is unsupported, or a required helper is "
                            "absent (psmux needs `pwsh` on PATH); see `bmad-loop diagnose`"
                        )
                common["mux"] = mux
            # The synthesizing variant additionally needs `paths`; the plain
            # variant does not accept it. `construct_error` is family-declared —
            # `()` for a family that cannot fail construction (generic), or e.g.
            # `(OpencodeServerError,)` for one that can — and becomes a SystemExit
            # so a run aborts with a clean message instead of a traceback.
            # `except ():` catches nothing, which is exactly right for the `()` case.
            # A SIGNATURE mismatch is not a declared failure and no family names it,
            # so it escaped both arms as a bare traceback until the second one below
            # (#569): the bootstrap keyword set grows, and an out-of-tree class whose
            # `__init__` does not accept a keyword this function passes is refused by
            # the interpreter, not by the family. That arm keys on traceback DEPTH
            # because depth is what separates the two TypeErrors — binding fails
            # before any `__init__` frame is pushed, a raise from inside one carries
            # that frame. ORDER MATTERS: a family that declares `TypeError` in its own
            # `construct_error` keeps the `error: {e}` line above, unchanged.
            cls = builder.dev if synthesizes else builder.plain
            build_kwargs = {**common, "paths": paths} if synthesizes else common
            try:
                # heterogeneous **kwargs: pyright unions the dict values; per-arg error is spurious
                by_cfg[key] = cls(**build_kwargs)  # pyright: ignore[reportArgumentType]
            except builder.construct_error as e:
                raise SystemExit(f"error: {e}") from e
            except TypeError as e:
                # A binding failure is raised by the interpreter BEFORE any __init__
                # frame is pushed, so the traceback holds this frame alone. A
                # TypeError from inside a working __init__ carries that frame too and
                # is a bug in that package: it must surface as itself, on the same
                # rule the ImportError arm above states. Errs toward re-raising — a
                # mismatch behind a Python-level metaclass `__call__` or a
                # `super().__init__` call reads as deeper and re-raises, which is
                # today's behavior; relabelling a real bug is the direction that would
                # cost a diagnosis. Only valid while this `except` sits in the SAME
                # FRAME as the call — do not extract the construct call into a helper
                # or widen the `try`, either breaks it silently.
                if e.__traceback__ is None or e.__traceback__.tb_next is not None:
                    raise
                raise SystemExit(
                    f"error: profile {profile.name!r}: adapter kind "
                    f"{profile.adapter!r} rejected this run's adapter keywords: "
                    f"{type(e).__name__}: {e}"
                ) from e
        adapters[role] = by_cfg[key]
    return adapters


def mux_reason_label(reason: str) -> str:
    """Human wording for a MuxBackendInfo.reason, shared by `mux` and validate."""
    return {
        "env": "forced by BMAD_LOOP_MUX_BACKEND",
        "policy": f"set by [mux] backend in {policy_mod.POLICY_FILE}",
        "platform-default": f"platform default for {sys.platform}",
        "first-match": "first available platform match",
        # not "no registered backend is available": `_select` reaches `fallback` when no
        # *available* backend matches this platform — an available backend registered for
        # another platform leaves the reason here just the same.
        "fallback": "fallback (no available backend matches this platform)",
    }.get(reason, reason)


def platform_preflight(project: Path) -> list[Finding]:
    """Probe the platform-selected seams — the terminal multiplexer and the process
    host — for `cmd_validate`, returning the findings in emission order.

    A backend reports its own readiness through ``available()`` / ``version()``, so
    a new OS or transport surfaces here by *registering* rather than by adding a
    ``sys.platform`` branch to validate. The process host is named so a
    misselection (e.g. the Windows host picked on Linux) is visible at a glance.

    ``project`` is read only to name the host/interpreter mismatch behind #332 — a
    win32 interpreter working on a WSL UNC path. Selection is unaffected by it: for
    a win32 interpreter psmux *is* the right pick, so this warns rather than
    re-chooses.
    """
    from .adapters.multiplexer import (
        detect_multiplexers,
        external_backend_errors,
        fold_version,
        get_multiplexer,
    )
    from .process_host import get_process_host

    found: list[Finding] = []

    try:
        backend = get_multiplexer()
        label = type(backend).__name__
        # Defensive fold: an out-of-tree backend can break the seam's
        # single-line promise, and this string lands in an inline message.
        version = fold_version(backend.version())
        if backend.available():
            found.append(
                Finding(
                    "mux.backend",
                    "ok",
                    f"multiplexer {label} available" + (f" ({version})" if version else ""),
                    {"backend": label, "available": True, "version": version},
                )
            )
        else:
            found.append(
                Finding(
                    "mux.backend",
                    "problem",
                    f"multiplexer {label} unavailable"
                    + (f" (reports {version})" if version else "")
                    + " — its transport binary is missing, the version is unsupported, or a "
                    "required helper is absent (psmux needs `pwsh` on PATH); "
                    "see `bmad-loop diagnose`",
                    {"backend": label, "available": False, "version": version},
                )
            )
    except Exception as e:  # selection or readiness must not abort validate
        found.append(Finding("mux.preflight", "problem", f"multiplexer preflight failed: {e}"))

    try:
        infos = detect_multiplexers()
    except Exception as e:
        # Advisory, so it must not abort validate — but it must not be silent either.
        # Two findings below read `infos`: `mux.selection` vanishes entirely, and the
        # #332 warning degrades to its no-backend wording. Without this line the report
        # shows a healthy `mux.backend` (independent, from `get_multiplexer`) above a
        # warning naming no backend — which reads as "selection failed" when what
        # actually failed was detection.
        found.append(Finding("mux.backends-detected", "warning", f"mux detection failed: {e}"))
        infos = []
    if len(infos) > 1:  # a lone tmux needs no listing; keep single-backend output stable
        listed = ", ".join(
            i.name
            + ("*" if i.selected else "")
            + (
                " (available" + (f", {i.version}" if i.version else "") + ")"
                if i.available
                else " (unavailable)"
            )
            for i in infos
        )
        # The text flattens each row into a suffix soup ("tmux*, psmux
        # (unavailable)") whose trailing `*` a consumer would have to parse to
        # learn which backend is selected. The detail keeps the rows themselves.
        found.append(
            Finding(
                "mux.backends-detected",
                "ok",
                f"mux backends: {listed} — `bmad-loop mux` for details",
                {
                    "backends": [
                        {
                            "name": i.name,
                            "matches_platform": i.matches_platform,
                            "available": i.available,
                            "version": i.version,
                            "selected": i.selected,
                            "reason": i.reason,
                        }
                        for i in infos
                    ]
                },
            )
        )
    # Not gated on the backend count like the listing above: an "(unavailable)"
    # that a raising probe forced is a fold, not the host's answer, and a lone
    # backend is the one an operator most needs told about (DW-464). A warning —
    # selection already degraded past it, as for a failed external.
    for i in infos:
        if i.probe_error:
            found.append(
                Finding(
                    "mux.backend-probe",
                    "warning",
                    f"mux backend {i.name} probe failed: {i.probe_error}",
                    {"backend": i.name, "error": i.probe_error},
                )
            )
    chosen = next((i for i in infos if i.selected), None)
    if chosen:
        # Emitted for EVERY reason, not just the forced ones (#332): the reason that
        # most needs naming is `platform-default`, which is how a win32 interpreter
        # silently lands on psmux. detail keeps the raw enum, not mux_reason_label's
        # prose: the label is wording ("set by [mux] backend in
        # .bmad-loop/policy.toml"), the enum is the value MuxBackendInfo.reason
        # actually carries.
        #
        # Severity follows the reason. `fallback` is the one `_select` returns when no
        # *available* backend matches this platform, and its label says exactly that — so
        # emitting it at "ok" would print a green line whose own text contradicts it.
        # It stays a warning rather than a problem because `mux.backend` above already
        # carries the problem for that host; this line only names how it got there.
        found.append(
            Finding(
                "mux.selection",
                "warning" if chosen.reason == "fallback" else "ok",
                f"multiplexer selection {mux_reason_label(chosen.reason)}",
                {"backend": chosen.name, "reason": chosen.reason},
            )
        )

    # A warning, not a problem and not a note: an installed package the operator
    # asked for did not load, which is a real failure — but selection already
    # degraded past it (a failed external can never be the selected backend), so
    # the preflight outcome above is authoritative and the verdict must not flip.
    # `cmd_mux` has always printed this same condition as `warning:`; validate was
    # the outlier, pinned to "ok" because promoting inserts "  warning: " into the
    # text (render() keeps the double prefix by design) and the TUI rendered that
    # text verbatim. Since #210 the TUI reads `validate --json` and styles from the
    # severity field, so the severity is free to say what the message already does.
    for ep_name, reason in sorted(external_backend_errors().items()):
        found.append(
            Finding(
                "mux.external-backend",
                "warning",
                f"external mux backend '{ep_name}' failed to load: {reason}",
                {"entry_point": ep_name, "error": reason},
            )
        )

    try:
        host = type(get_process_host()).__name__
        found.append(Finding("host.process", "ok", f"process host: {host}", {"host": host}))
    except Exception as e:  # a bad BMAD_LOOP_PROCESS_HOST must report, not crash
        found.append(Finding("host.process", "problem", f"process host preflight failed: {e}"))

    # A `warning`, never a `problem`: every seam above is healthy for this interpreter,
    # so the verdict and the exit code must not flip — what is wrong is the interpreter,
    # and only the operator can swap it.
    if sys.platform == "win32" and is_wsl_unc_path(project):
        # State only what the evidence supports: win32 + a distro path is NOT proof of a
        # WSL shell — `cd \\wsl.localhost\...` from native PowerShell reaches the same
        # condition, and the interop env markers do not survive the boundary (see
        # `is_wsl_unc_path`) — so the WSL remedy stays conditional. The backend clause
        # names what was *actually* chosen (a forced choice would otherwise contradict
        # `mux.selection` above) and is dropped when selection failed (`chosen is None`):
        # inventing a backend is the exact failure this check exists to stop.
        picked = (
            f"{chosen.name} was selected and the distro's own tmux is invisible to it"
            if chosen
            else "the distro's own tmux is invisible to it"
        )
        found.append(
            Finding(
                "host.win32-on-wsl-path",
                "warning",
                "the native-Windows build (this interpreter reports win32) is working on a "
                f"WSL distro path — {picked}; if you are running from a WSL shell, install "
                "bmad-loop with the WSL/Linux Python instead",
                # `project` is deliberately NOT carried here: `validate --json` is not a
                # sanitized surface, and a distro path ends in the *Linux* username,
                # which the egress redactor does not know.
                {"backend": chosen.name if chosen else None, "platform": sys.platform},
            )
        )

    return found


def build_run_state(
    *,
    run_id: str,
    project: Path,
    repo_root: Path,
    policy: Policy,
    epic_filter: int | None,
    story_filter: str | None,
    max_stories: int | None,
    source: str,
    spec_folder: str,
    trusted_config_digest: str,
    run_dir_identity: tuple[int, int] | None,
    initiative: str = "",
    initiative_folder: str = "",
    store_topology: dict[str, str | None] | None = None,
    ticket_epic_filter: str = "",
    parent_initiative: str | None = None,
    worker: WorkerSeed | None = None,
) -> RunState:
    """Assemble the launch-time :class:`RunState` for a fresh run.

    ``policy_snapshot`` freezes ``policy`` at launch so every later display reads
    the weights the run actually launched under; ``source`` / ``spec_folder``
    record which queue the run dispatches (a stories manifest vs sprint-status);
    ``spec_folder`` is dropped for a source without one.

    ``trusted_config_digest`` is carried here **as well as** stamped out of the
    tree by :func:`compose_run` (#498). The out-of-tree file is the one resume
    trusts; this copy is the secondary that travels with the run directory — see
    ``RunState.trusted_config_digest`` for why a run that outlives its state key
    needs one.

    ``repo_root`` records the git root code work happens in (``paths.repo_root``),
    which equals ``project`` unless the BMAD config sets a `repo_root:` override.
    ``runs.rearm_escalation`` runs out of process and reads it back to advance the
    attempt baseline in the tree the proof-of-work gate actually measures.

    ``run_dir_identity`` is the run dir's mint-time identity
    (:func:`_claim_identity` of the composer's claim, DW-446) — what the verify
    stream's pin compares the run dir it opens against.

    ``initiative`` / ``initiative_folder`` are the v7 active initiative and its
    folder (``ProjectPaths.active_initiative`` / ``initiative_folder``), pinned only
    for a tickets run, whose tree reads refuse once the live initiative differs;
    every other source records them empty. ``store_topology`` is the classified
    ticket store (``ticketstore.StoreTopology.to_dict``), and ``ticket_epic_filter``
    the ``--epic`` selector resolved to an epic slug, likewise tickets only.
    ``parent_initiative`` is a chained child run's parent (``initiative`` then
    names the child), likewise tickets only.

    ``worker`` seeds a parallel fan-out worker run (`workerrun`): the four tree
    pins (``initiative``, ``initiative_folder``, ``parent_initiative``,
    ``store_topology``) and ``target_branch`` come verbatim from the seed — the
    coordinator's — instead of the arguments, the unit rides ``story_filter`` with
    ``max_stories = 1``, and the ``worker_*`` pins are stamped (``worker_carry``:
    a re-cut unit's earlier spend; ``worker_repos``: its reserved code repositories)."""
    tickets = source == worksource.SOURCE_TICKETS
    if worker is not None:
        initiative = worker.initiative
        initiative_folder = worker.initiative_folder
        parent_initiative = worker.parent_initiative
        store_topology = worker.store_topology
        story_filter = worker.unit
        max_stories = 1
    state = RunState(
        run_id=run_id,
        project=str(project),
        repo_root=str(repo_root),
        run_dir_identity=run_dir_identity,
        started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        policy_snapshot=policy.to_dict(),
        epic_filter=epic_filter,
        story_filter=story_filter,
        max_stories=max_stories,
        source=source,
        spec_folder=spec_folder if worksource.traits_for(source).has_spec_folder else "",
        initiative=initiative if tickets else "",
        initiative_folder=initiative_folder if tickets else "",
        store_topology=dict(store_topology or {}) if tickets else {},
        ticket_epic_filter=ticket_epic_filter if tickets else "",
        parent_initiative=parent_initiative if tickets else None,
        trusted_config_digest=trusted_config_digest,
    )
    if worker is not None:
        state.target_branch = worker.target_branch
        state.worker_of = worker.worker_of
        state.worker_slot = worker.slot
        state.worker_slots = worker.slots
        state.worker_base = worker.base
        state.worker_carry = dict(worker.carry) if worker.carry is not None else None
        state.worker_repos = worker.repos
    return state


def _run_store_topology(
    paths: bmadconfig.ProjectPaths, policy: Policy, source: str, *, chained: bool = False
) -> dict[str, str | None]:
    """The ticket-store topology a tickets run records at its start (``{}`` for any
    other source, and when there is no initiative folder to classify — the
    preflight's ``tickets.initiative-*`` checks own that refusal). The run preflight
    refused every unrunnable store already, so a store refused here changed in
    between; that raises :class:`ticketstore.TicketStoreError` rather than starting
    unrecorded. ``chained``: ``paths`` are a chained run's, re-rooted on its child
    (:func:`ticketstore.assess_store`)."""
    if source != worksource.SOURCE_TICKETS:
        return {}
    result = ticketstore.assess_store(paths, policy.unit_isolation, chained=chained)
    if result is None:
        return {}
    if isinstance(result, ticketstore.StoreRefusal):
        raise ticketstore.TicketStoreError(
            "the ticket store no longer classifies at run start (it changed after the "
            "preflight) — run `bmad-loop validate` and start the run again"
        )
    return result.to_dict()


def _engine_cls_for(
    source: str,
    spec_folder: str,
    *,
    engine_cls: type[Engine],
    stories_engine_cls: type[StoriesEngine],
    tickets_engine_cls: type[TicketsEngine] | None = None,
) -> tuple[type[Engine], dict[str, str]]:
    """The engine class a story run from ``source`` is built with, and the extra
    constructor kwargs that class takes beyond the shared ones.

    A source the registry does not carry (a run state persisted by a newer
    version) raises :class:`worksource.UnknownSource`, and a registered source
    that cannot run yet raises :class:`worksource.SourceNotRunnable` — neither is
    rebuilt as a sprint run. The classes are injected so ``cli``'s module-level
    names — and the tests' monkeypatches of them — stay the ones built.
    ``tickets_engine_cls`` None is :class:`~bmad_loop.tickets_engine.TicketsEngine`."""
    if not worksource.resumable_traits_for(source).runnable:
        worksource.refuse_unrunnable(source)
    if source == worksource.SOURCE_STORIES:
        return stories_engine_cls, {"spec_folder": spec_folder}
    if source == worksource.SOURCE_TICKETS:
        if tickets_engine_cls is None:
            from .tickets_engine import TicketsEngine

            tickets_engine_cls = TicketsEngine
        return tickets_engine_cls, {}
    return engine_cls, {}


@dataclass
class ComposedRun:
    """The composed-but-not-yet-run artifacts a ``compose_*`` returns for its
    callback to render from — shared by :func:`compose_run`, :func:`compose_sweep`,
    and :func:`compose_resume`.

    ``engine`` is ready to :meth:`run`; ``run_id`` names the run for the attach
    hint. ``run_dir`` / ``state`` / ``journal`` are the persisted context a caller
    other than the CLI can inspect."""

    engine: Engine
    run_id: str
    run_dir: Path
    state: RunState
    journal: Journal


def parallel_source_conflict(state: RunState, scm: policy_mod.ScmPolicy) -> str | None:
    """The refusal text when ``state``'s run cannot be resumed or re-armed under
    the live ``[scm]`` policy ``scm`` because of parallel fan-out, else None.
    Every gesture that resumes or re-arms a run judges it before its first
    write: ``resume`` (``cli._prepare_resume_locked``), each ``resolve`` path
    (``cli._resolve_pre_session_gates``, ahead of ``--reverify``,
    ``--adopt-branch`` and the re-arm, and ``cli._resolve_config_refusal``),
    a finished run's ``--reverify`` before it mints the replay run
    (``cli._resolve_reverify_finished``), the TUI re-arm (``TuiApp._do_rearm``,
    re-judged under the state lock) and the TUI replan (``TuiApp._do_replan``,
    ``TuiApp._ticket_replan_worker``).

    Under ``max_parallel > 1`` a story run whose recorded work source is not
    tickets (a sprint or stories run, including one ``run --spec`` started)
    would otherwise build one unit at a time under a policy that asks for more,
    in silence; a chained initiative child run (``parent_initiative`` set) is a
    tickets run, which the coordinator fans out. A run still holding parallel
    units not landed (`coordinator.unsettled_parallel_units`) needs its
    coordinator whatever max_parallel now says, so a config that cannot run one
    (`coordinator.coordination_config_ok`) is refused too.

    A sweep takes only that last arm. It persists no source (its ``source``
    reads as the ``"sprint-status"`` default), and a sweep that cannot fan its
    bundles out runs them one at a time, journaling why
    (``coordinator-unavailable``), so its source does not refuse it; its
    stranded parallel units do, as a story run's do. Any other run type is
    never refused."""
    if state.run_type not in ("story", "sweep"):
        return None
    n = scm.max_parallel
    sweep = state.run_type == "sweep"
    if not sweep and n > 1 and state.source != worksource.SOURCE_TICKETS:
        return (
            f"run {state.run_id}: [scm] max_parallel = {n} runs tickets only, and this "
            f"run's work source is {state.source!r}; set max_parallel = 1 to resume it"
        )
    units = unsettled_parallel_units(state.workers, state.integration_queue)
    if units and not coordination_config_ok(
        isolation=scm.isolation, branch_per=scm.branch_per, merge_strategy=scm.merge_strategy
    ):
        return stranded_parallel_reason(state.run_id, units)
    return None


class SweepOptionsError(ValueError):
    """Persisted selector-bearing sweep options are unsafe to resume."""


class SweepPinError(ValueError):
    """A sweep would resume under another BMAD v7 initiative than it started on."""


def sweep_initiative_conflict(
    state: RunState, paths: bmadconfig.ProjectPaths, *, rerooted: bool = False
) -> str | None:
    """The refusal text when a sweep would resume on another initiative than the
    one it pinned at launch (``RunState.initiative``), else None. Every story run
    is None here: a tickets run checks its pin on each tree read instead.

    On v7 the ledger and the pre-answer store both belong to one initiative
    (``ProjectPaths.deferred_work``, ``decisions.store_scope``), and a sweep's
    triage, bundles and run-local decisions name that ledger's DW ids, so a
    resume under a switched initiative would apply them to a different ledger
    whose ids mean other entries. The live side is ``paths.active_initiative``
    (``""`` off v7). A sweep that started with no initiative active pins
    ``""``; one written before the pin existed reads the same, which on a v7
    project with an initiative active is refused rather than guessed.

    A chained child's run-end sweep (``state.parent_initiative`` set) works the
    child's ledger but is pinned to the PARENT, as the chained run is
    (:func:`runs.paths_for_state`). ``rerooted`` names which paths the caller
    passes, and is never inferred from their values — a live config naming the
    child loads paths that look re-rooted:

    - ``rerooted=False`` (default): ``bmadconfig.load_paths`` output. Passes only
      while the live ``active_initiative`` names ``state.parent_initiative``.
    - ``rerooted=True``: :func:`runs.paths_for_state` output, which raised
      unless the live config named the parent. Passes only when the paths are
      rooted on the child (``active_initiative`` and the initiative folder's name
      are ``state.initiative``).

    An unchained sweep is judged the same either way (``paths_for_state``
    returns its loaded paths unchanged)."""
    if state.run_type != "sweep":
        return None
    if state.parent_initiative is not None:
        return _chained_sweep_conflict(state, paths, rerooted=rerooted)
    pinned = state.initiative
    live = paths.active_initiative if paths.era == "v7" else ""
    if pinned == live:
        return None
    started = f"initiative {pinned!r}" if pinned else "no active initiative"
    now = repr(live) if live else "unset"
    fix = (
        f"set `[core] active_initiative` back to {pinned!r}"
        if pinned
        else "unset `[core] active_initiative`"
    )
    return (
        f"sweep {state.run_id} started on {started}, but the active initiative is now "
        f"{now}; its ledger and pre-answers belong to the initiative it started on. "
        f"To resume it, {fix} (_bmad/custom/config.user.toml); otherwise start a new sweep"
    )


def _chained_sweep_conflict(
    state: RunState, paths: bmadconfig.ProjectPaths, *, rerooted: bool
) -> str | None:
    """:func:`sweep_initiative_conflict` for a chained child's sweep."""
    parent = state.parent_initiative
    child = state.initiative
    live = paths.active_initiative if paths.era == "v7" else ""
    folder = paths.initiative_folder if paths.era == "v7" else None
    if rerooted:
        if live == child and folder is not None and folder.name == child:
            return None
        found = (
            f"its paths are rooted on initiative {live!r} ({folder})"
            if live
            else "its paths are rooted on no initiative"
        )
    else:
        if live == parent:
            return None
        found = f"the active initiative is now {repr(live) if live else 'unset'}"
    return (
        f"sweep {state.run_id} works child initiative {child!r} of parent initiative "
        f"{parent!r}, but {found}; its ledger and pre-answers belong to that child. "
        f"To resume it, set `[core] active_initiative` back to {parent!r} "
        "(_bmad/custom/config.user.toml); otherwise start a new sweep"
    )


@dataclass(frozen=True)
class SweepResumeOptions:
    values: dict[str, Any]
    only_ids: tuple[str, ...] | None
    min_severity: str | None
    digest: str | None = None


def load_sweep_resume_options(
    run_dir: Path,
    *,
    required: bool = False,
    expected_digest: str | None = None,
) -> SweepResumeOptions:
    """Load bounded, non-redirected sweep.json bytes and validate selectors."""

    def corrupt(message: str, *, cause: BaseException | None = None) -> SweepResumeOptions:
        # Runs from before the selector marker deliberately treated a missing or
        # malformed options file as the legacy unrestricted shape.  Keep that
        # compatibility while current selector-capable runs fail closed.
        if not required:
            return SweepResumeOptions({}, None, None)
        error = SweepOptionsError(message)
        if cause is not None:
            raise error from cause
        raise error

    opts_path = run_dir / "sweep.json"
    if is_link_like(opts_path):
        raise SweepOptionsError("sweep.json must not be a link-like path")
    # Windows refuses opening a directory before fstat can classify it.  Keep
    # nonregular paths on the fail-closed boundary rather than misclassifying
    # that open error as a tolerant legacy-file read failure.
    if opts_path.exists() and not opts_path.is_file():
        raise SweepOptionsError("sweep.json must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(opts_path, flags)
    except FileNotFoundError:
        if required:
            raise SweepOptionsError("sweep.json is missing for this selector-capable run")
        return SweepResumeOptions({}, None, None)
    except OSError as exc:
        return corrupt(f"sweep.json cannot be opened: {exc}", cause=exc)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise SweepOptionsError("sweep.json must be a regular file")
        if opened.st_size > _MAX_SWEEP_OPTIONS_BYTES:
            raise SweepOptionsError(f"sweep.json exceeds {_MAX_SWEEP_OPTIONS_BYTES} bytes")
        chunks: list[bytes] = []
        remaining = _MAX_SWEEP_OPTIONS_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        return corrupt(f"sweep.json cannot be read: {exc}", cause=exc)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > _MAX_SWEEP_OPTIONS_BYTES:
        raise SweepOptionsError(f"sweep.json exceeds {_MAX_SWEEP_OPTIONS_BYTES} bytes")
    digest = hashlib.sha256(data).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        raise SweepOptionsError("sweep.json no longer matches the options bound at launch")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return corrupt("sweep.json is not valid UTF-8", cause=exc)
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as exc:
        return corrupt("sweep.json is not valid JSON", cause=exc)
    if not isinstance(loaded, dict):
        return corrupt("sweep.json must contain a JSON object")
    opts: dict[str, Any] = loaded
    if required:
        missing = [key for key in ("only", "min_severity") if key not in opts]
        if missing:
            raise SweepOptionsError(
                "sweep.json is missing current selector field(s): " + ", ".join(missing)
            )
    raw_only = opts.get("only")
    only_present = "only" in opts
    only_valid = (
        isinstance(raw_only, list)
        and bool(raw_only)
        and all(
            isinstance(value, str)
            and value.startswith("DW-")
            and value.removeprefix("DW-").isdecimal()
            for value in raw_only
        )
    )
    if raw_only is None:
        only_ids = None
    elif only_valid:
        assert isinstance(raw_only, list)
        only_ids = tuple(dict.fromkeys(str(value) for value in raw_only))
    else:
        return corrupt("sweep.json has a malformed 'only' selector")

    raw_min = opts.get("min_severity")
    min_present = "min_severity" in opts
    if raw_min is None:
        min_severity = None
    elif raw_min in ("low", "medium", "high", "critical"):
        assert isinstance(raw_min, str)
        min_severity = raw_min
    else:
        return corrupt("sweep.json has an invalid 'min_severity' selector")

    if only_ids is not None and min_severity is not None:
        return corrupt("sweep.json cannot contain both 'only' and 'min_severity'")
    # Version-zero callers predate selectors and must never inherit selector-
    # shaped keys from a stray or replaced options file.  Current callers pass
    # ``required=True`` and bind these exact bytes through RunState.
    if not required or not only_present:
        only_ids = None
    if not required or not min_present:
        min_severity = None
    return SweepResumeOptions(opts, only_ids, min_severity, digest)


def validate_sweep_options_version(version: int) -> None:
    """Refuse state whose sweep options semantics this binary cannot interpret."""
    if version not in (0, SWEEP_OPTIONS_VERSION):
        raise SweepOptionsError(
            f"unsupported sweep options version {version}; this binary supports legacy 0 "
            f"or current {SWEEP_OPTIONS_VERSION}"
        )


def validate_sweep_options_binding(
    version: int, expected_digest: str, options: SweepResumeOptions
) -> None:
    """Bind current sweep options to the exact bytes published at launch."""
    if version == SWEEP_OPTIONS_VERSION and options.digest != expected_digest:
        raise SweepOptionsError("sweep.json no longer matches the options bound at launch")


def _claim_identity(claim: os.stat_result) -> tuple[int, int] | None:
    """The run dir's mint-time identity record (DW-446) from the composer's claim —
    the ``lstat`` of the directory this process just created, before any session
    can reach it — or None for a zero inode, which carries no identity, so every
    pin compared against it refuses. On the dir-fd verify-stream arm and for the
    mount writers that is no change (a zero inode never matched), but the win32
    verify-stream arm, which before DW-446 wrote through a zero-inode run dir, now
    REFUSES it (accepted 2026-09-27): each lost log tail is journaled as the
    verify record's ``capture_error`` and verification proceeds without it. The
    run journal and ``state.json`` do not refuse: they write unpinned and the
    journal records one ``journal-unpinned`` row (``reason="no-record"``)."""
    if claim.st_ino == 0:
        return None
    return (claim.st_dev, claim.st_ino)


def _claim_run_dir(run_dir: Path) -> os.stat_result:
    """Take exclusive ownership of a fresh run directory, refusing an id that
    already names a run.

    A **claim**, not a check, and that distinction is the whole point:
    ``exist_ok=False`` makes the directory's creation and the collision refusal one
    atomic operation, so what follows may treat "this run dir is ours" as PROVEN
    rather than inferred. :func:`_unwind_composition` deletes this directory
    wholesale on a failed composition, and inference is not good enough to license
    an ``rmtree``.

    The hazard is not hypothetical. ``run_id`` is caller-supplied through the
    hidden ``--run-id`` flag on both ``run`` and ``sweep``, and the composers ran
    straight into ``Journal(run_dir)``, whose ``mkdir(parents=True,
    exist_ok=True)`` adopts an existing directory without complaint. So pointing
    ``--run-id`` at a *pre-existing* paused, stopped or finished run published this
    composition's ``state.json`` over that run's, and then — once ``make_adapters``
    raised its reachable ``SystemExit`` — unwound the whole thing: journal, logs,
    tasks and out-of-tree state, permanently. ``delete_run``'s guard does not cover
    it, since that guard refuses only a *live* session and a paused or finished run
    has none.

    Refusing before anything is published is what makes that unreachable, so this
    MUST stay outside the composers' ``try`` — a refusal that reached the unwind
    arm would delete the very run it exists to protect. ``SystemExit`` matches the
    other launch-time refusals an operator reads as an ``error:`` line
    (``_reject_bad_run_id``, and ``make_adapters``' six sites).

    Applied to a minted id too, not just a supplied one. ``new_run_id`` is a
    timestamp plus two random bytes, so a same-second collision is remote rather
    than impossible — and a guard that holds for every id lets callers state the
    freshness of their run dir flatly instead of qualifying it by provenance."""
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as e:
        raise SystemExit(
            f"error: run {run_dir.name} already exists — refusing to compose over it. "
            "`--run-id` must name a run that does not exist yet."
        ) from e
    try:
        return run_dir.stat(follow_symlinks=False)
    except BaseException:
        # The directory is still empty and exclusively ours. If its identity
        # cannot be captured, take the just-published claim back here because the
        # outer composition unwind cannot safely identify it without the token.
        with suppress(OSError):
            run_dir.rmdir()
        raise


def _unwind_composition(
    project: Path,
    run_dir: Path,
    journal: Journal | None,
    composer_claim: os.stat_result,
) -> None:
    """Remove the run a failed ``compose_*`` had already published, so a launch
    that aborts partway leaves nothing behind.

    Safe as a wholesale removal only because :func:`_claim_run_dir` created this
    directory with ``exist_ok=False`` moments earlier: the run being deleted is
    provably this composition's, never a pre-existing one the caller named.

    Reached from an ``except BaseException`` arm, because the failure it exists
    for is a :class:`SystemExit`: :func:`make_adapters` raises one at six sites
    (unresolvable profile, unknown adapter kind, a kind that fails to load, a
    construction failure, an adapter class that rejects a bootstrap keyword, an
    unusable multiplexer), every one of them *after* ``save_state`` has published
    a run dir carrying ``finished=False`` / ``crashed=False`` and no
    ``run-start``. Nothing reconciles that shape —
    :func:`runs.reconcile_stale_worktrees` only touches ``is_finished`` runs — so
    it lingers as a resumable-looking empty run.

    :func:`runs.delete_run` is the right primitive rather than a bare ``rmtree``
    because it also drops the run's out-of-tree state dir (``_discard_state_dir``),
    which is what covers the config-digest stamp the composers write between the
    state and the pid.

    ``force=False``, deliberately. ``force`` is documented there as the
    *operator's* explicit override, and there is no operator here — this is an
    automatic unwind. What it would skip is the one guard protecting the one state
    where a run dir is load-bearing: an untagged live ``bmad-loop-<id>`` session,
    for which that directory is the only ownership proof a later prune can read.
    :func:`_claim_run_dir` rules out a session belonging to a *pre-existing run* at
    this id — there is no such run — but not an orphaned session outliving the run
    dir it was named for, which this launch would then be deleting the only
    ownership proof of while never having spawned a session of its own. Narrower
    than the case this paragraph used to argue, and still real. When the guard does
    fire the cost is exactly the pre-fix behavior, a stranded run dir, which is no
    worse than what this replaces; ``force=True`` would trade that bounded cost for
    an unbounded one.

    Best-effort, and never raising: the caller is already unwinding an exception
    the operator has to see, and a cleanup failure replacing it is the one outcome
    that must not happen. The enumerable failures are :class:`runs.LiveSessionError`
    (the guard refusing), ``OSError`` (the removal, or ``project.resolve()`` on a
    path the OS cannot canonicalize) and ``RuntimeError`` (how ``Path.resolve``
    reports a symlink loop below 3.13 — see ``runs._discard_state_dir``). It is not
    written as that tuple because ``delete_run`` reaches the multiplexer registry
    through :func:`runs.live_session_may_be_ours`, an extension point an out-of-tree
    backend can make raise anything, so an enumerated list is one a third-party
    backend falsifies. ``Exception`` and not ``BaseException``: a
    ``KeyboardInterrupt`` arriving during the cleanup still belongs to the operator.

    But not *silent*, which is a separate decision from not *raising* and was
    previously conflated with it. "Repair writes must raise" (AGENTS.md) cannot be
    honored literally here — raising is precisely what would swallow the launch
    error — so the obligation it encodes is discharged by reporting instead.
    Swallowing a failed unwind leaves exactly the resumable-looking ghost run this
    function exists to prevent, and leaves it inferable only from the ABSENCE of an
    effect: the operator reads the launch error, and nothing anywhere says the
    cleanup after it did not happen."""
    try:
        runs.delete_run(
            project,
            run_dir,
            _expected_composer_pid=os.getpid(),
            _expected_composer_claim=composer_claim,
        )
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        print(
            f"warning: could not remove the partially composed run {run_dir.name}: "
            f"{detail} — it may look resumable; remove it with "
            f"`bmad-loop delete {run_dir.name}`",
            file=sys.stderr,
        )
        # The journal lives INSIDE the run dir, so this lands for every failure that
        # leaves one behind — the guard refusing, or a failed `rmtree` — which is
        # also the only case where a ghost run is what the operator will find. When
        # `_discard_state_dir` is instead what failed the dir is already gone, and
        # `Journal.append` opens the run dir confined, without a mkdir, so it raises
        # OSError rather than resurrecting the run it just removed. Suppressed, and the
        # stderr line above still carries the report.
        #
        # ``journal`` is None when the composer aborted between claiming the run dir
        # and building the Journal — a window only a signal can realistically land
        # in. Guarded explicitly rather than left to the ``suppress`` above: an
        # AttributeError on None IS an Exception and would be swallowed, so the
        # code would work by accident while reading as though a Journal were
        # guaranteed. The stderr report is the part that matters and is unaffected.
        if journal is not None:
            with suppress(Exception):
                journal.append("composition-unwind-failed", run_id=run_dir.name, error=detail)


def _chained_child_refusal(paths: bmadconfig.ProjectPaths, parent: str) -> str | None:
    """Why ``paths`` are not rooted on a child initiative of ``parent``, or None.
    The child must be listed in the parent's ``[[initiative]]`` table, read as the
    tickets preflight reads it (``install._initiative_children``) from the
    parent's folder: the child folder's sibling named ``parent``, the sibling
    :meth:`~bmadconfig.ProjectPaths.with_initiative` derives the child from."""
    child, folder = paths.active_initiative, paths.initiative_folder
    if paths.era != "v7" or folder is None or not child or child == parent:
        rooted = repr(child) if child else "no initiative"
        return (
            f"a chained run of parent initiative {parent!r} needs paths rooted on one "
            f"of its child initiatives, not on {rooted} ({paths.era})"
        )
    children, breakdown, fault = install._initiative_children(folder.parent / parent)
    if fault:
        return (
            f"a chained run of parent initiative {parent!r} cannot confirm {child!r} is "
            f"one of its child initiatives: reading {breakdown} failed: {fault}"
        )
    if children is None:
        return (
            f"a chained run of parent initiative {parent!r} needs paths rooted on one "
            f"of its child initiatives, not on {child!r}: {breakdown} lists no "
            "`[[initiative]]` children"
        )
    if child not in children:
        listed = ", ".join(children) or "none"
        return (
            f"a chained run of parent initiative {parent!r} needs paths rooted on one "
            f"of its child initiatives, not on {child!r}: {breakdown} lists {listed}"
        )
    return None


def compose_run(
    *,
    project: Path,
    paths: bmadconfig.ProjectPaths,
    policy: Policy,
    run_id: str | None,
    epic_filter: int | None,
    story_filter: str | None,
    max_stories: int | None,
    source: str,
    spec_folder: str,
    sweep_factory: SweepFactory,
    make_adapters: MakeAdapters,
    engine_cls: type[Engine],
    stories_engine_cls: type[StoriesEngine],
    trusted_config_digest: str,
    tickets_engine_cls: type[TicketsEngine] | None = None,
    profiles: dict[str, CLIProfile] | None = None,
    plugin_grants: GrantSet = GrantSet.empty(),
    ticket_epic_filter: str = "",
    parent_initiative: str | None = None,
    worker: WorkerSeed | None = None,
) -> ComposedRun:
    """Stand up a run: allocate the run dir, persist state + pid, build the
    adapters, and wire the engine — everything ``cmd_run`` did inline between its
    preflight gates and ``engine.run()``.

    ``profiles`` carries ``cmd_run``'s single :func:`resolve_profiles` resolution —
    the same one ``trusted_config_digest`` was computed from — so the stamped
    baseline describes the bytes these adapters are built from rather than a second
    read of an agent-writable file (#461 point 4). ``None`` resolves fresh.

    ``trusted_config_digest`` is stamped into the run's out-of-tree state dir
    (#498), so the baseline ``resume`` warns off is not sitting in the tree the
    driven sessions write to, **and** onto the :class:`RunState` as the secondary
    that travels with the run dir. The out-of-tree copy is preferred whenever it
    exists, which is what keeps the in-tree one from being worth tampering with;
    ``RunState.trusted_config_digest`` states the split and why both are needed.

    ``make_adapters`` and the engine classes are injected (rather than imported
    here) so ``cli`` supplies its own module-level names — keeping the test
    suite's ``monkeypatch.setattr(cli, "Engine"/"_make_adapters", ...)`` effective.

    ``plugin_grants`` is the launch's frozen plugin grant set (#496/#497), read
    once by the caller and handed to the engine's registry build. The default is
    no grants (fail closed), never "read the store" — this layer does not read it.
    A fatal plugin verdict raises out of the engine build and unwinds the run.

    ``ticket_epic_filter`` is a tickets run's ``--epic`` selector, already resolved
    to an epic slug by the caller (``epic_filter`` stays None for such a run, and
    ``story_filter`` carries the resolved ticket ref).

    ``parent_initiative`` is set only for a chained child run: ``paths`` are then
    that child's (``ProjectPaths.with_initiative``), so the run pins the child as
    its ``initiative`` and folder, and records the parent
    (``RunState.parent_initiative``, which :func:`runs.paths_for_state` re-roots
    on). Paths not rooted on a child of it raise ValueError before anything is
    published (:func:`_chained_child_refusal`): off v7, with no active initiative
    folder, naming the parent itself, or naming an initiative the parent's
    ``[[initiative]]`` table does not list — or a parent with no such table, or
    whose table cannot be read. The caller arms ``sweep_factory`` with the same
    parent.

    ``worker`` composes a parallel fan-out worker run (`workerrun`) for one ticket
    unit. ``paths`` are already re-rooted on the coordinator's state
    (:func:`runs.paths_for_state`), so the chained-child pre-check is skipped, and
    the store topology is NOT re-classified: the tree pins, ``target_branch``, the
    unit (``story_filter``, with ``max_stories = 1``) and the ``worker_*`` pins all
    come from the seed (:func:`build_run_state`). The caller passes a
    ``sweep_factory`` that refuses, since a worker never sweeps.
    """
    if worker is not None:
        story_filter = worker.unit
        max_stories = 1
    elif parent_initiative is not None and (
        refusal := _chained_child_refusal(paths, parent_initiative)
    ):
        raise ValueError(refusal)
    run_id = run_id or runs.new_run_id()
    run_dir = project / RUNS_DIR / run_id
    # Before the claim: a store that changed since the preflight leaves nothing behind.
    # A worker copies its coordinator's classification verbatim (`build_run_state`).
    store_topology = (
        _run_store_topology(paths, policy, source, chained=parent_initiative is not None)
        if worker is None
        else None
    )
    # Outside the try below, and it must stay there: a collision refusal that
    # reached `_unwind_composition` would delete the run it exists to protect.
    composer_claim = _claim_run_dir(run_dir)
    # Composition is atomic from the first published artifact onward: everything
    # below either lands whole or is unwound (see :func:`_unwind_composition`,
    # which also states why the arm is `BaseException` and not `Exception`).
    # The guard opens on the statement immediately after the claim, because the
    # claim is what publishes that first artifact — the run DIRECTORY itself, which
    # is what a later `--run-id` collides with. Neither statement below can
    # realistically fail (`build_run_state` is a pure constructor, and `Journal`
    # mkdirs `exist_ok=True` over a directory this frame just created), but a
    # signal can land between any two statements, and the arm is `BaseException`
    # exactly so that case unwinds instead of stranding an empty run dir. The state
    # is built FIRST so the journal can be pinned to it: the constructor writes no
    # row, and `run-start` below stays the run's first.
    journal: Journal | None = None
    try:
        state = build_run_state(
            run_id=run_id,
            project=project,
            repo_root=paths.repo_root,
            policy=policy,
            epic_filter=epic_filter,
            story_filter=story_filter,
            max_stories=max_stories,
            source=source,
            spec_folder=spec_folder,
            trusted_config_digest=trusted_config_digest,
            run_dir_identity=_claim_identity(composer_claim),
            initiative=paths.active_initiative,
            initiative_folder=(
                str(paths.initiative_folder) if paths.initiative_folder is not None else ""
            ),
            store_topology=store_topology,
            ticket_epic_filter=ticket_epic_filter,
            parent_initiative=parent_initiative,
            worker=worker,
        )
        journal = Journal(run_dir, pin=state)
        # State becoming resumable and the pid making this process live are one
        # publication.  An explicit-id resume waits for the pid rather than entering
        # between these writes and double-driving the freshly composed run.
        with state_lock(run_dir):
            save_state(run_dir, state)
            # After the run dir exists (the claim created it above) and before the pid
            # lands: the ordering `reconcile_orphan_state_dirs` reads runs in, and a
            # stamp that cannot be written fails the launch before an observer can
            # see a live run.
            runs.write_trusted_config_digest(project, run_id, trusted_config_digest)
            # The grant set this launch read, for the parallel workers it may
            # spawn: each refuses unless the store still digests to this.
            runs.write_trusted_grants_digest(project, run_id, grants_digest(plugin_grants))
            runs.write_pid(run_dir)
        adapters = make_adapters(project, run_dir, policy, profiles=profiles)
        journal.append(
            "run-start",
            run_id=run_id,
            source=state.source,
            adapter_dev=policy.adapter.resolved("dev").name,
            adapter_review=policy.adapter.resolved("review").name,
        )
        common = dict(
            paths=paths,
            policy=policy,
            adapter=adapters["dev"],
            review_adapter=adapters["review"],
            retro_adapter=adapters["retro"],
            run_dir=run_dir,
            journal=journal,
            state=state,
            max_stories=max_stories,
            epic_filter=epic_filter,
            story_filter=story_filter,
            sweep_factory=sweep_factory,
            plugin_grants=plugin_grants,
        )
        cls, extra = _engine_cls_for(
            source,
            spec_folder,
            engine_cls=engine_cls,
            stories_engine_cls=stories_engine_cls,
            tickets_engine_cls=tickets_engine_cls,
        )
        # heterogeneous **kwargs: pyright unions the dict values; per-arg error is spurious
        engine: Engine = cls(**common, **extra)  # pyright: ignore[reportArgumentType]
    except BaseException:
        _unwind_composition(project, run_dir, journal, composer_claim)
        raise
    return ComposedRun(engine=engine, run_id=run_id, run_dir=run_dir, state=state, journal=journal)


def compose_sweep(
    *,
    project: Path,
    paths: bmadconfig.ProjectPaths,
    policy: Policy,
    run_id: str | None,
    prompting: bool,
    decisions_only: bool,
    max_bundles: int | None,
    repeat: bool | None,
    max_cycles: int | None,
    trigger: str,
    make_adapters: MakeAdapters,
    sweep_engine_cls: type[SweepEngine],
    trusted_config_digest: str,
    only_ids: tuple[str, ...] | None = None,
    min_severity: str | None = None,
    profiles: dict[str, CLIProfile] | None = None,
    on_started: Callable[[], None] | None = None,
    plugin_grants: GrantSet = GrantSet.empty(),
    parent_initiative: str | None = None,
    worker: WorkerSeed | None = None,
    owner_run: str | None = None,
) -> ComposedRun:
    """Stand up a sweep run: allocate the run dir, persist state + pid, record the
    sweep options, build the adapters, and wire the ``SweepEngine`` — everything
    ``cli._start_sweep`` did inline before ``engine.run()``.

    ``profiles`` carries an already-resolved :func:`resolve_profiles` mapping down
    to ``make_adapters``. The child-sweep factory passes the same one it gated on,
    so the adapters are built from the validated bytes instead of a fresh read of
    an agent-writable file (#461 point 4); ``cmd_sweep`` (human-present) omits it.
    ``trusted_config_digest`` lands in the run's out-of-tree state dir and, as the
    travelling secondary, on the :class:`RunState` — see :func:`compose_run`.

    ``sweep.json`` freezes the launch options so a resume rebuilds the same sweep
    (see :func:`compose_resume`). ``make_adapters`` and ``sweep_engine_cls`` are
    injected so ``cli`` supplies its own module-level names — keeping the test
    suite's ``monkeypatch.setattr(cli, "SweepEngine"/"_make_adapters", ...)``
    effective.

    ``parent_initiative`` is set only for the run-end sweep of a chained child
    (``RunState.parent_initiative`` of the run that triggered it): ``paths`` are
    then that child's (:func:`runs.paths_for_state`), so the sweep works the
    child's ledger and pins the child as its ``initiative``, and it records the
    parent, which a resume finds still active (:func:`sweep_initiative_conflict`).
    Recorded on v7 only.

    ``plugin_grants`` is the launch's frozen grant set, as in :func:`compose_run`.
    For the auto-sweep child it is the set the PARENT's launch read, held by the
    factory closure: a plugin changed or granted since then is judged against the
    launch's grants, and a fatal verdict raises from the engine build — before
    ``on_started`` — so the parent records ``sweep-auto-not-started``.

    ``on_started`` is the auto-sweep parent's latch (``engine.SweepFactory``'s
    ``started`` thunk, threaded through ``cli._start_sweep``): a parent run spends
    its one trigger for this ``trigger`` string only if this fires.
    ``cmd_sweep`` passes nothing — a human started that one, and there is no
    trigger to spend.

    It fires as the LAST statement of the composition block, which is the boundary
    that makes "started" mean something the parent can act on: from here the child
    owns a published run dir, ``sweep.json`` and a live pid file, so a later
    failure leaves a run ``bmad-loop resume`` can pick up rather than nothing at
    all. Before commit ``9c7a284`` the boundary had to sit at ``save_state``
    instead — an abort anywhere after it stranded a resumable-looking run dir, and
    :func:`compose_resume` will rebuild a sweep from ``state.json`` alone,
    tolerating a missing ``sweep.json``, so "it never got far enough to resume"
    was not true of the intervening steps. What moved it here is that block's
    ``except BaseException`` arm, added by that commit, which unwinds the whole
    partial composition.

    That premise has one documented exception, and it is worth reading rather than
    waving at: :func:`_unwind_composition` is best-effort — ``force=False`` leaves
    ``runs.delete_run``'s live-session guard armed, and the call sits under
    ``suppress(Exception)`` — so a refused or failed unwind CAN leave a resumable
    child behind while ``on_started`` never fired. On the auto path that needs a
    live ``bmad-loop-<id>`` session at this run's id, and the path mints the id
    here: ``cli._sweep_factory`` calls ``_start_sweep`` with no ``run_id``, and the
    only caller that supplies one is ``cmd_sweep`` (``--run-id``), which passes no
    ``on_started``. So reaching it needs a live session at an id that names no run
    of its own — an orphan outliving its run dir — because a collision with a run
    that still EXISTS is now refused before anything is published
    (:func:`_claim_run_dir`), and a :func:`runs.new_run_id` collision is remote to
    begin with. The latch boundary is not the place to answer what is left.

    Firing inside the block rather than after it is deliberate for the same
    reason: should the latch itself raise, the unwind covers it, and the parent's
    in-memory flag — set BEFORE its write, see ``engine._maybe_auto_sweep`` —
    refuses a second attempt either way. At-most-once therefore holds independently
    of the unwind; what the unwind decides is only what that refusal costs. Normally
    it refuses a child that left nothing behind; under the refused unwind above it
    refuses one that is composed and resumable, which is the better of the two.
    Neither is a second launch, and that is the safe direction for a launcher.

    The launch's grant digest is stamped out of the tree, as in :func:`compose_run`,
    so a sweep that coordinates parallel workers holds the set each worker is
    judged against.

    ``worker`` composes a parallel fan-out worker of a v7 sweep (`workerrun`) for
    one bundle: ``paths`` are already re-rooted on the coordinator's state
    (:func:`runs.paths_for_state`), the store topology is NOT re-classified, the
    tree pins and ``target_branch`` come from the seed, the bundle key rides
    ``story_filter`` with ``max_stories = 1``, and the ``worker_*`` pins are
    stamped (as :func:`build_run_state` does for a tickets worker). The options are
    forced to one unprompted, non-repeating cycle of one bundle under the trigger
    ``worker``, and that is what ``sweep.json`` freezes for a resume.

    ``owner_run`` is set only for an auto-sweep composed inside a running engine
    (``cli._sweep_factory``, from ``runs.owner_run_dir()``): the id of that run,
    pinned as ``RunState.owner_run`` so ``stop`` of the owner and the owner's
    engine find this sweep's worker runs (`runs.nested_sweep_runs`)."""
    # Validate the typed seam as well as argparse callers: frontends and auto
    # sweeps call this composer directly, and an invalid or unresumably large
    # selector must fail before a run directory is published.
    from .sweep import select_entries

    select_entries((), only_ids=only_ids, min_severity=min_severity)
    if worker is not None:
        prompting = False
        decisions_only = False
        max_bundles = 1
        repeat = False
        max_cycles = 1
        trigger = "worker"
        parent_initiative = worker.parent_initiative
    v7 = paths.era == "v7"
    options = {
        "prompting": prompting,
        "decisions_only": decisions_only,
        "max_bundles": max_bundles,
        "repeat": repeat,
        "max_cycles": max_cycles,
        "only": list(only_ids) if only_ids is not None else None,
        "min_severity": min_severity,
        "trigger": trigger,
    }
    options_text = json.dumps(options, indent=2)
    options_bytes = options_text.encode("utf-8")
    options_digest = hashlib.sha256(options_bytes).hexdigest()
    if len(options_bytes) > _MAX_SWEEP_OPTIONS_BYTES:
        raise SweepOptionsError(f"sweep options exceed {_MAX_SWEEP_OPTIONS_BYTES} bytes")

    run_id = run_id or runs.new_run_id()
    run_dir = project / RUNS_DIR / run_id
    # v7: the ledger and the bundle plans live in the ticket store, so a sweep
    # records its topology as a tickets run does (before the claim, for the same
    # reason): `SweepEngine` shares a store no checkout carries and publishes an
    # accepted plan in a store's own repository, and a resume refuses a changed one.
    # A worker copies its coordinator's classification verbatim.
    if worker is not None:
        store_topology = dict(worker.store_topology)
    elif v7:
        store_topology = _run_store_topology(paths, policy, worksource.SOURCE_TICKETS)
    else:
        store_topology = {}
    # Same claim, same reason, same placement outside the try as in `compose_run`.
    composer_claim = _claim_run_dir(run_dir)
    # Atomic from the first published artifact onward, exactly as in `compose_run`
    # — same reason, same opening on the statement after the claim, and one more
    # artifact to unwind (`sweep.json`).
    journal: Journal | None = None
    try:
        state = RunState(
            run_id=run_id,
            project=str(project),
            repo_root=str(paths.repo_root),
            run_dir_identity=_claim_identity(composer_claim),
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            policy_snapshot=policy.to_dict(),
            run_type="sweep",
            sweep_options_version=SWEEP_OPTIONS_VERSION,
            sweep_options_digest=options_digest,
            trusted_config_digest=trusted_config_digest,
            # v7: the initiative whose ledger this sweep works, which a resume
            # must find unchanged (`sweep_initiative_conflict`).
            initiative=paths.active_initiative if v7 else "",
            initiative_folder=(
                str(paths.initiative_folder) if v7 and paths.initiative_folder is not None else ""
            ),
            # a chained child's sweep: the parent its pin names (above: the child)
            parent_initiative=parent_initiative if v7 else None,
            store_topology=store_topology,
            # a nested auto-sweep: the run whose engine composed it (`stop` and
            # the owner's wait find this sweep's worker runs through it)
            owner_run=owner_run,
        )
        if worker is not None:
            state.initiative = worker.initiative
            state.initiative_folder = worker.initiative_folder
            state.story_filter = worker.unit
            state.max_stories = 1
            state.target_branch = worker.target_branch
            state.worker_of = worker.worker_of
            state.worker_slot = worker.slot
            state.worker_slots = worker.slots
            state.worker_base = worker.base
            state.worker_carry = dict(worker.carry) if worker.carry is not None else None
        journal = Journal(run_dir, pin=state)
        # Persist the sweep options atomically (tmp + os.replace), the way save_state
        # writes state.json: a resume reads this back to rebuild the SweepEngine, so a
        # crash mid-write must not leave a torn file the recovery path then chokes on.
        sweep_path = run_dir / "sweep.json"
        sweep_tmp = sweep_path.with_suffix(".json.tmp")
        sweep_tmp.write_bytes(options_bytes)
        atomic_replace(sweep_tmp, sweep_path)
        # Publish selector-capable state only after its required options file is
        # complete. The state lock keeps state.json + pid indivisible to resume;
        # ordering sweep.json ahead of both closes the kill window where a marked
        # run was visible but could never be resumed without widening its scope.
        with state_lock(run_dir):
            save_state(run_dir, state)
            # Out of the tree, same ordering and same reason as compose_run's stamp.
            runs.write_trusted_config_digest(project, run_id, trusted_config_digest)
            # The grant set this launch read, for the parallel workers it may
            # spawn: each refuses unless the store still digests to this.
            runs.write_trusted_grants_digest(project, run_id, grants_digest(plugin_grants))
            runs.write_pid(run_dir)
        adapters = make_adapters(project, run_dir, policy, profiles=profiles)
        journal.append("run-start", run_id=run_id, run_type="sweep", trigger=trigger)
        engine: Engine = sweep_engine_cls(
            paths=paths,
            policy=policy,
            adapter=adapters["dev"],
            review_adapter=adapters["review"],
            triage_adapter=adapters["triage"],
            run_dir=run_dir,
            journal=journal,
            state=state,
            prompting=prompting,
            decisions_only=decisions_only,
            max_bundles=max_bundles,
            repeat=repeat,
            max_cycles=max_cycles,
            only_ids=only_ids,
            min_severity=min_severity,
            plugin_grants=plugin_grants,
        )
        if on_started is not None:
            on_started()
    except BaseException:
        _unwind_composition(project, run_dir, journal, composer_claim)
        raise
    return ComposedRun(engine=engine, run_id=run_id, run_dir=run_dir, state=state, journal=journal)


def compose_resume(
    *,
    project: Path,
    paths: bmadconfig.ProjectPaths,
    run_dir: Path,
    state: RunState,
    policy: Policy,
    journal: Journal,
    sweep_factory: SweepFactory,
    make_adapters: MakeAdapters,
    engine_cls: type[Engine],
    stories_engine_cls: type[StoriesEngine],
    sweep_engine_cls: type[SweepEngine],
    tickets_engine_cls: type[TicketsEngine] | None = None,
    profiles: dict[str, CLIProfile] | None = None,
    sweep_options: SweepResumeOptions | None = None,
    plugin_grants: GrantSet = GrantSet.empty(),
) -> ComposedRun:
    """Rebuild the engine for a paused/interrupted run and return it ready to
    :meth:`run` — the adapter build + engine selection ``cli._resume_paused_run``
    did inline.

    ``state`` arrives already re-stamped and persisted by the caller: the resume
    policy-snapshot reconciliation and the pause/pid/graceful-stop bookkeeping stay
    CLI-side (their ordering is load-bearing — see ``_resume_paused_run``), so this
    lifts only the composition. The variant is selected from persisted run state:
    ``run_type == "sweep"`` rebuilds a ``SweepEngine`` from ``sweep.json``;
    otherwise ``source`` picks ``StoriesEngine`` vs ``Engine``, restoring the
    launching scope + cap so a resumed ``--epic N`` run keeps its filter. The engine
    classes and ``make_adapters`` are injected so ``cli``'s ``monkeypatch.setattr``
    seams bite.

    ``profiles`` carries the caller's single :func:`resolve_profiles` resolution —
    the one the re-stamped ``state.trusted_config_digest`` was computed from — so
    the new baseline describes the bytes these adapters are built from rather than
    a second read of an agent-writable file (#461 point 4). ``None`` resolves
    fresh.

    ``plugin_grants`` is the resume's frozen grant set, as in :func:`compose_run`.
    Unlike the two launches this has no unwind, so the caller preflights the
    grants before its first side effect (``cli._prepare_resume_locked``); the
    engine build stays the gate.

    A story run whose persisted ``source`` this version cannot drive — unknown to
    the registry, or registered but not runnable yet — raises before any side
    effect (:func:`_engine_cls_for`)."""
    if state.run_type == "sweep":
        validate_sweep_options_version(state.sweep_options_version)
        # `paths` are the run's own: re-rooted on a chained sweep's child
        if (conflict := sweep_initiative_conflict(state, paths, rerooted=True)) is not None:
            raise SweepPinError(conflict)
        story_engine = None
    else:
        # stories mode is pinned in run state at launch, so resume rebuilds the
        # same picker (StoriesEngine) without any flag. An unrecognised persisted
        # source is refused here, ahead of the session kills below.
        story_engine = _engine_cls_for(
            state.source,
            state.spec_folder,
            engine_cls=engine_cls,
            stories_engine_cls=stories_engine_cls,
            tickets_engine_cls=tickets_engine_cls,
        )
    resolved_sweep_options = (
        sweep_options
        if sweep_options is not None
        else (
            load_sweep_resume_options(
                run_dir,
                required=state.sweep_options_version >= SWEEP_OPTIONS_VERSION,
                expected_digest=(
                    state.sweep_options_digest
                    if state.sweep_options_version == SWEEP_OPTIONS_VERSION
                    else None
                ),
            )
            if state.run_type == "sweep"
            else None
        )
    )
    if state.run_type == "sweep":
        assert resolved_sweep_options is not None
        validate_sweep_options_binding(
            state.sweep_options_version,
            state.sweep_options_digest,
            resolved_sweep_options,
        )
    # drop any stale agent session so the run spins up a fresh one (a stopped or
    # interrupted run can leave a lingering bmad-loop-<id> session behind) — in
    # this registry, and, tag-proven, in any registry the session predates: a
    # same-named one left there blocks the new session's create.
    runs.kill_session(run_dir.name)
    for blocker in runs.kill_displaced_session(project, run_dir.name):
        journal.append("displaced-session-not-cleared", detail=blocker)
        print(
            f"warning: run {run_dir.name}: a stale agent session in an older "
            f"registry may block this resume — {blocker}; if the resume fails to "
            "create its session, check it with `bmad-loop cleanup`",
            file=sys.stderr,
        )
    adapters = make_adapters(project, run_dir, policy, profiles=profiles)
    if state.run_type == "sweep":
        assert resolved_sweep_options is not None
        opts = resolved_sweep_options.values
        engine: Engine = sweep_engine_cls(
            paths=paths,
            policy=policy,
            adapter=adapters["dev"],
            review_adapter=adapters["review"],
            triage_adapter=adapters["triage"],
            run_dir=run_dir,
            journal=journal,
            state=state,
            prompting=bool(opts.get("prompting", False)),
            decisions_only=bool(opts.get("decisions_only", False)),
            max_bundles=opts.get("max_bundles"),
            repeat=opts.get("repeat"),
            max_cycles=opts.get("max_cycles"),
            only_ids=resolved_sweep_options.only_ids,
            min_severity=resolved_sweep_options.min_severity,
            plugin_grants=plugin_grants,
        )
    else:
        story_common = dict(
            paths=paths,
            policy=policy,
            adapter=adapters["dev"],
            review_adapter=adapters["review"],
            retro_adapter=adapters["retro"],
            run_dir=run_dir,
            journal=journal,
            state=state,
            # restore the launching scope + cap so a resumed `--epic N` run keeps
            # picking within N instead of silently widening to every epic.
            epic_filter=state.epic_filter,
            story_filter=state.story_filter,
            max_stories=state.max_stories,
            sweep_factory=sweep_factory,
            plugin_grants=plugin_grants,
        )
        assert story_engine is not None
        cls, extra = story_engine
        # heterogeneous **kwargs: pyright unions the dict values; per-arg error is spurious
        engine = cls(**story_common, **extra)  # pyright: ignore[reportArgumentType]
    return ComposedRun(
        engine=engine, run_id=run_dir.name, run_dir=run_dir, state=state, journal=journal
    )
