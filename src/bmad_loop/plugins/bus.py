"""HookBus: dispatch lifecycle stages to plugin hooks (declarative + python).

The bus is the single fan-out point between the engine's stages and the loaded
plugins. It enforces the two invariants that keep plugins safe:

  * **No-op fast path.** ``active(stage)`` is an O(1) set membership test
    precomputed at build time. A run with no plugin bound to a stage never
    builds a context or calls ``emit`` — zero-plugin runs stay byte-identical.
  * **Failure isolation.** Every hook — subprocess or in-process Python — is
    wrapped. A python hook that raises is caught (``except Exception`` only;
    ``RunStopped``/SIGTERM as ``BaseException`` propagate), journalled, and the
    offending instance disabled for the rest of the run. A declarative hook that
    errors (timeout, bad interpreter) fails open by default (the run survives);
    ``fail_closed`` turns an error into a defer veto.
  * **Stop-aware declarative hooks** (DW-353). Declarative hooks run through
    :func:`bmad_loop.childrun.run_child`, which kills the hook's whole process
    tree on a timeout or a pending HARD stop request. An interrupted hook is
    neither an error nor a veto: the bus journals ``plugin-hook-interrupted``
    and re-raises :class:`~bmad_loop.childrun.ChildInterrupted`, which the
    engine turns into a hard stop (``RunStopped``) — even under ``fail_closed``.

  * **Trust is the registry's.** The bus dispatches only ``LoadedPlugin.active``
    plugins — never a refused project plugin or an un-enabled builtin
    ``[python]`` one, not even its declarative hooks (#496/#497) — and never
    re-derives trust from a manifest's source. A granted plugin's ``{scripts}``
    already points at its verified snapshot. Declarative hooks run with
    ``PYTHONDONTWRITEBYTECODE=1`` so a Python hook never writes ``.pyc`` files.
  * **Writer dispatches are announced.** Before an active plugin whose manifest
    is not ``read_only`` dispatches anything for a stage, the bus calls the
    optional ``on_writer_dispatch(plugin, stage)`` callback — once per plugin per
    ``emit`` — so the engine can void a ``[verify] reuse_unchanged`` token the
    hook may have staled. ``read_only`` plugins dispatch silently.

  * **Notes from either path.** An in-process hook calls ``ctx.note()``; a
    declarative hook lists ``notes`` (``{"code", "detail"}`` objects) in its
    last-line stdout JSON, fed through the same ``ctx.note()``. Both are
    journalled as ``plugin-note`` once the hook returns. A malformed declarative
    note is journalled as ``plugin-note-invalid`` — never a veto, a raise, or a
    disabled plugin.
  * **Stdout JSON is stdout only** (DW-655/656). The payload is the last
    non-empty line of the hook's stdout; stderr is never parsed (it joins stdout
    only in a blocking hook's exit-code veto reason), so a warning on stderr
    cannot hide it. A last stdout line shaped ``{...}`` that fails to decode is
    journalled as ``plugin-hook-json-invalid`` and its payload ignored — never a
    veto, a raise, or a disabled plugin.

Dispatch order is registry order (manifest ``priority`` then load order).
Mutations pipeline — a later plugin sees an earlier plugin's edits. Vetoes are
collected without short-circuit so order can never hide a severer objection;
the context resolves the most-conservative one.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from ..childrun import ChildInterrupted, run_child
from .context import MUTABLE_FIELDS, VETO_ACTIONS, HookContext, Veto
from .model import LoadedPlugin
from .registry import PluginRegistry

# (returncode, stdout, stderr) — the declarative-hook transport. Injectable so
# tests can drive the bus without spawning real subprocesses. The streams stay
# separate so stderr can never hide the stdout JSON line (DW-655).
HookRunner = Callable[..., "tuple[int, str, str]"]


class _HookError(Exception):
    """A declarative hook could not run to completion (timeout / launch failure),
    as distinct from a clean non-zero exit. Decides fail-open vs fail-closed."""


def _run_subprocess(
    cmd: str, *, cwd: str | None, env: dict[str, str], timeout: int
) -> tuple[int, str, str]:
    """Default declarative-hook transport: a shell command with the plugin env,
    capturing stdout and stderr separately, run through the stop-aware
    :func:`run_child` (DW-353) — the same seam as the deterministic verify
    commands, so a timeout or a pending hard stop kills the hook's whole process
    tree. An interrupted hook raises :class:`ChildInterrupted`, deliberately not
    ``_HookError``: a hard stop is not a hook failure and must never become a
    fail-closed veto.

    Output decodes with ``errors="replace"`` (#383): a hook's output is arbitrary
    operator-tool text whose bytes are not ours to constrain, and a strict decode
    raised ``UnicodeDecodeError`` — a ``ValueError``, named by neither ``except``
    arm below — which escaped ``_HookError``, the bus's designed
    transport-failure channel, and crashed the run, losing even a passing hook's
    exit code. Same fix and reasoning as ``verify.run_verify_commands`` (#378).

    Returns ``(returncode, stdout, stderr)``, the streams unjoined: the bus parses
    its JSON from stdout alone (DW-655)."""
    try:
        child = run_child(cmd, cwd=cwd, env=env, timeout=timeout)
    except OSError as e:
        raise _HookError(str(e)) from e
    if child.interrupted:
        raise ChildInterrupted(f"hook interrupted by a hard stop request: {cmd}")
    if child.timed_out or child.returncode is None:
        raise _HookError(f"timed out after {timeout}s")
    return child.returncode, child.stdout, child.stderr


def _instance_stages(instance: Any) -> set[str]:
    """The stages an in-process plugin handles: every ``on_<stage>`` method it
    defines. Lets ``active()`` stay precise — a python plugin only marks the
    stages it actually implements, so the fast path holds for the rest."""
    return {
        name[3:]
        for name in dir(instance)
        if name.startswith("on_") and callable(getattr(instance, name, None))
    }


def _hook_env(ctx: HookContext, lp: LoadedPlugin) -> dict[str, str]:
    """The ``BMAD_LOOP_*`` environment a declarative hook reads — the run's
    identity fields, the unit fields an in-process hook reads off the context
    (``project_dir``, ``spec_file``, ``ticket.ref``, ``initiative``,
    ``sweep_bundle``, ``gate_started_at``), plus the plugin's resolved settings as
    ``BMAD_LOOP_SETTING_*``. Generalizes ``engine._run_engine_hook``'s env block
    to any plugin/stage.

    A bus-owned field whose value is unset is *absent* from the hook env, even
    when the orchestrator's own environment exports that name: the env starts
    from ``os.environ``, so an inherited ``BMAD_LOOP_*`` (a run launched from
    inside another session's env) would otherwise stand in for a field this
    stage does not carry."""
    env = dict(os.environ)
    ticket = ctx.ticket
    gate_started_at = ctx.gate_started_at
    fields = {
        "BMAD_LOOP_STAGE": ctx.stage,
        "BMAD_LOOP_RUN_ID": ctx.run_id,
        "BMAD_LOOP_RUN_DIR": ctx.run_dir or "",
        "BMAD_LOOP_REPO_ROOT": ctx.repo_root or "",
        "BMAD_LOOP_WORKTREE": ctx.worktree or ctx.repo_root or "",
        "BMAD_LOOP_STORY_KEY": ctx.story_key or "",
        "BMAD_LOOP_ROLE": ctx.role or "",
        "BMAD_LOOP_PHASE": ctx.phase or "",
        "BMAD_LOOP_BRANCH": ctx.branch or "",
        "BMAD_LOOP_AGENTS": ",".join(ctx.agents),
        # at-least-once stages only (post_migrate); the consumer's dedup key
        "BMAD_LOOP_DELIVERY_ID": ctx.delivery_id or "",
        # post_rollback only (DW-322): completed | paused | failed
        "BMAD_LOOP_ROLLBACK_OUTCOME": ctx.rollback_outcome or "",
        "BMAD_LOOP_PROJECT_DIR": ctx.project_dir or "",
        "BMAD_LOOP_SPEC_FILE": ctx.spec_file or "",
        # tickets mode only: the unit key (E.M)
        "BMAD_LOOP_TICKET_REF": ticket.ref if ticket is not None else "",
        "BMAD_LOOP_INITIATIVE": ctx.initiative or "",
        "BMAD_LOOP_SWEEP_BUNDLE": "1" if ctx.sweep_bundle else "",
        # epoch seconds; repr() is the shortest round-tripping decimal
        "BMAD_LOOP_GATE_STARTED_AT": repr(gate_started_at) if gate_started_at is not None else "",
        "BMAD_LOOP_PLUGIN": lp.name,
    }
    for key, value in fields.items():
        if value == "":
            env.pop(key, None)  # unset: never an inherited stand-in
        else:
            env[key] = value
    # a Python hook must not write __pycache__ into its (snapshot) dir: the next
    # verify would refuse the snapshot and every launch would rebuild it.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # the plugin's *resolved* settings (defaults overlaid by [plugins.<name>]),
    # not bare manifest defaults, so a declarative hook sees the operator's config.
    for key, value in lp.settings.items():
        env[f"BMAD_LOOP_SETTING_{key.upper()}"] = str(value)
    return env


def _last_json(stdout: str) -> dict[str, Any] | None:
    """A declarative hook may emit a JSON object on its last non-empty stdout
    line to mutate the context. Any other last line is plain advisory log text
    (``None``). A ``{...}``-shaped last line that fails to decode raises the
    decode error — :class:`json.JSONDecodeError`, a plain ``ValueError`` for an
    integer past the int-string limit, or ``RecursionError`` for very deep
    nesting — rather than reading as advisory text, so the bus, which knows the
    plugin and stage, can journal it (DW-656)."""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        if line.startswith("{") and line.endswith("}"):
            payload = json.loads(line)
            return payload if isinstance(payload, dict) else None
        return None
    return None


class HookBus:
    """Fan stage emits out to every loaded plugin. Build once per run from the
    registry; share with the engine."""

    def __init__(
        self,
        registry: PluginRegistry,
        journal: Any = None,
        *,
        runner: HookRunner | None = None,
        on_writer_dispatch: Callable[[str, str], None] | None = None,
    ):
        self._registry = registry
        self._journal = journal
        self._runner = runner or _run_subprocess
        # (plugin name, stage) -> None, called before a non-read_only plugin
        # dispatches; the engine's verify-reuse void (see module docstring).
        self._on_writer_dispatch = on_writer_dispatch
        # plugins disabled mid-run after an in-process hook raised (failure
        # isolation): skipped for every subsequent stage.
        self._disabled: set[str] = set()
        # precompute the active-stage set for the O(1) fast path.
        self._active: set[str] = set()
        self._py_stages: dict[str, set[str]] = {}
        for lp in registry.plugins():
            if not lp.active:
                continue  # refused / un-enabled: nothing of it runs (#496/#497)
            for hook in lp.manifest.hooks:
                self._active.add(hook.stage)
            if lp.instance is not None:
                stages = _instance_stages(lp.instance)
                if stages:
                    self._py_stages[lp.name] = stages
                    self._active.update(stages)

    # ----------------------------------------------------------- fast path

    def active(self, stage: str) -> bool:
        """True iff some loaded plugin binds ``stage``. The engine guards every
        emit with this so a zero-plugin run does no work."""
        return stage in self._active

    def any_active(self) -> bool:
        return bool(self._active)

    def active_plugins(self) -> list[str]:
        """Names of plugins that bind at least one stage — for a one-line
        run-start journal entry when (and only when) plugins are live."""
        out: list[str] = []
        for lp in self._registry.plugins():
            if not lp.active:
                continue
            if lp.manifest.hooks or lp.name in self._py_stages:
                out.append(lp.name)
        return out

    # -------------------------------------------------------------- dispatch

    def emit(self, stage: str, ctx: HookContext) -> HookContext:
        """Dispatch ``stage`` to every plugin bound to it, in registry order.
        Returns the same context (carrying mutations + collected vetoes). A no-op
        when no plugin binds the stage."""
        if stage not in self._active:
            return ctx
        for lp in self._registry.plugins():
            if not lp.active or lp.name in self._disabled:
                continue
            hook = lp.manifest.hook_for(stage)
            py = lp.instance is not None and stage in self._py_stages.get(lp.name, ())
            if (
                (hook is not None or py)
                and not lp.manifest.read_only
                and self._on_writer_dispatch is not None
            ):
                self._on_writer_dispatch(lp.name, stage)
            if hook is not None:
                self._dispatch_declarative(lp, hook, ctx)
            if py:
                self._dispatch_python(lp, stage, ctx)
        return ctx

    def _dispatch_declarative(self, lp: LoadedPlugin, hook: Any, ctx: HookContext) -> None:
        """Run one declarative hook. The ``notes`` its stdout JSON lists go
        through ``ctx.note()`` attributed to the plugin, exactly as an in-process
        hook's, and are journalled as ``plugin-note`` after its ``plugin-hook``
        record — the same journal loop :meth:`_dispatch_python` uses."""
        ctx._current_plugin = lp.name
        first_note = len(ctx.notes)
        try:
            self._run_declarative(lp, hook, ctx)
        finally:
            self._journal_notes(lp.name, hook.stage, ctx, first_note)
            ctx._current_plugin = ""

    def _run_declarative(self, lp: LoadedPlugin, hook: Any, ctx: HookContext) -> None:
        cmd = lp.manifest.render(hook.cmd)
        env = _hook_env(ctx, lp)
        cwd = ctx.worktree or ctx.repo_root or None
        # post_story fires after an isolated unit merged and its worktree was
        # removed, so that path no longer exists and subprocess would raise
        # before the shell starts (#779). Only there does the project root stand
        # in; any other stage keeps the error — the root is the wrong tree for a
        # hook mid-story. ctx and BMAD_LOOP_WORKTREE keep the original path.
        if hook.stage == "post_story" and ctx.worktree and not os.path.isdir(ctx.worktree):
            cwd = ctx.repo_root or None
        try:
            rc, stdout, stderr = self._runner(cmd, cwd=cwd, env=env, timeout=hook.timeout_sec)
        except ChildInterrupted:
            # A hard stop, not a hook failure: no plugin-hook-error, no veto (even
            # under fail_closed). Journalled so the record says which hook the stop
            # cut short, then handed to the engine to become RunStopped.
            self._log("plugin-hook-interrupted", plugin=lp.name, stage=hook.stage)
            raise
        except _HookError as e:
            self._log("plugin-hook-error", plugin=lp.name, stage=hook.stage, error=str(e))
            if hook.blocking and hook.fail_closed:
                ctx.add_veto(
                    Veto("defer", f"plugin {lp.name!r} hook {hook.stage} errored: {e}", lp.name)
                )
            return
        explicit_veto = self._apply_stdout(lp, ctx, stdout, hook.stage)
        if not hook.blocking:
            self._log("plugin-hook", plugin=lp.name, stage=hook.stage, rc=rc)
            return
        # blocking hook: a non-zero exit vetoes (defer) unless the hook already
        # asked for a specific action via its stdout JSON.
        # The reason tail keeps both streams (stdout first): stderr is where a
        # failing hook usually explains itself.
        if rc != 0 and not explicit_veto:
            tail = (stdout + stderr).strip()[-500:]
            ctx.add_veto(
                Veto("defer", f"plugin {lp.name!r} hook {hook.stage} exited {rc}: {tail}", lp.name)
            )
        self._log("plugin-hook", plugin=lp.name, stage=hook.stage, rc=rc, blocking=True)

    def _apply_stdout(self, lp: LoadedPlugin, ctx: HookContext, stdout: str, stage: str) -> bool:
        """Merge a declarative hook's optional stdout-JSON: ``shared`` updates,
        whitelisted ``mutate`` fields, ``notes``, and an explicit ``veto``.
        Returns whether an explicit veto was supplied (so the exit-code path
        doesn't double-veto).

        Each ``notes`` entry is a ``{"code", "detail"}`` object recorded through
        ``ctx.note()`` — the in-process validation and truncation — and
        journalled by the caller. A malformed ``notes`` value or entry is
        journalled as ``plugin-note-invalid`` and otherwise ignored: it never
        vetoes, raises, or disables the plugin, and its valid siblings still
        land.

        The payload is read from ``stdout`` alone. A ``{...}`` last line that
        fails to decode is journalled as ``plugin-hook-json-invalid`` and the
        whole payload ignored — like a malformed note, it never vetoes, raises,
        or disables the plugin (DW-656)."""
        try:
            payload = _last_json(stdout)
        except (ValueError, RecursionError) as e:  # JSONDecodeError is a ValueError
            self._log("plugin-hook-json-invalid", plugin=lp.name, stage=stage, error=str(e))
            return False
        if not payload:
            return False
        if "notes" in payload:
            self._record_notes(lp, ctx, payload["notes"], stage)
        shared = payload.get("shared")
        if isinstance(shared, dict):
            ctx.shared.update(shared)
        mutate = payload.get("mutate")
        if isinstance(mutate, dict):
            for key, value in mutate.items():
                if key in MUTABLE_FIELDS:
                    setattr(ctx, key, value)
        veto = payload.get("veto")
        if isinstance(veto, dict) and veto.get("action") in VETO_ACTIONS:
            ctx.add_veto(Veto(veto["action"], str(veto.get("reason", "")), lp.name))
            return True
        return False

    def _record_notes(self, lp: LoadedPlugin, ctx: HookContext, notes: Any, stage: str) -> None:
        """Feed a declarative hook's stdout ``notes`` through ``ctx.note()``;
        journal each malformed part as ``plugin-note-invalid``."""
        if not isinstance(notes, list):
            self._log(
                "plugin-note-invalid",
                plugin=lp.name,
                stage=stage,
                error=f"notes must be a list, got {type(notes).__name__}",
            )
            return
        entries: list[Any] = notes  # type the JSON list for the loop below
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                error = f"notes[{index}] must be an object, got {type(entry).__name__}"
            elif "code" not in entry:
                error = f"notes[{index}] has no code"
            else:
                obj: dict[str, Any] = entry
                detail = obj.get("detail")
                try:
                    ctx.note(obj["code"], "" if detail is None else detail)
                    continue
                except ValueError as e:
                    error = f"notes[{index}]: {e}"
            self._log("plugin-note-invalid", plugin=lp.name, stage=stage, error=error)

    def _journal_notes(self, plugin: str, stage: str, ctx: HookContext, first: int) -> None:
        """Journal, as ``plugin-note``, every note ``plugin`` recorded on ``ctx``
        from index ``first`` on, in the order they were made."""
        for note in ctx.notes[first:]:
            if note.plugin == plugin:
                self._log(
                    "plugin-note",
                    plugin=plugin,
                    stage=stage,
                    code=note.code,
                    detail=note.detail,
                )

    def _dispatch_python(self, lp: LoadedPlugin, stage: str, ctx: HookContext) -> None:
        """Run one in-process plugin's hook, isolating any ``Exception`` it raises
        (journalled as ``plugin-error``; the instance is disabled for the run).

        Every note the plugin recorded with ``ctx.note()`` during this call is
        journalled as a ``plugin-note`` entry when the call ends, in the order the
        notes were made — on a raise too, so a hook's observations survive its
        failure. On a raise the ``plugin-error`` record comes first and the notes
        follow it."""
        instance = lp.instance
        ctx._current_plugin = lp.name
        first_note = len(ctx.notes)
        try:
            instance.hook(stage, ctx)  # type: ignore[union-attr]
        except Exception as e:  # isolate plugin failures; never BaseException
            self._log("plugin-error", plugin=lp.name, stage=stage, error=f"{type(e).__name__}: {e}")
            # disable the misbehaving instance for the rest of the run; its
            # declarative hooks (if any) keep working — they are out-of-process.
            self._disabled.add(lp.name)
            if getattr(instance, "fail_closed", False):
                ctx.add_veto(Veto("defer", f"plugin {lp.name!r} hook {stage} raised: {e}", lp.name))
        finally:
            self._journal_notes(lp.name, stage, ctx, first_note)
            ctx._current_plugin = ""

    def _log(self, kind: str, **fields: Any) -> None:
        if self._journal is not None:
            self._journal.append(kind, **fields)
